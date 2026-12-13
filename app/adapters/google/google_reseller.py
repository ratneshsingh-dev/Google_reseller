"""
Real Google Workspace Reseller API adapter.

Uses google-api-python-client (googleapiclient.discovery) with service
account credentials scoped to apps.order.
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

import structlog
from google.oauth2 import service_account
from googleapiclient.discovery import build

from app.adapters.google.http_client import authorized_http
from googleapiclient.errors import HttpError
from app.core.exceptions import SubscriptionAlreadyExistsError

from app.models.google_api import (
    GoogleChangePlanRequest,
    GoogleChangSeatsRequest,
    GoogleCreateCustomerRequest,
    GoogleCreateSubscriptionRequest,
    GoogleCustomer,
    GooglePostalAddress,
    GoogleSubscription,
    GoogleSubscriptionPlan,
    GoogleSubscriptionSeats,
)
from app.services.reseller_service import ResellerService

logger = structlog.get_logger(__name__)

_SCOPES = ["https://www.googleapis.com/auth/apps.order"]


def _build_service():
    admin_email = os.getenv("GOOGLE_ADMIN_EMAIL", "")

    # On Cloud Run: load credentials from GOOGLE_CREDENTIALS_JSON env var (JSON string)
    # Locally: fall back to credentials.json file
    creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON", "")
    if creds_json:
        import json
        from google.oauth2 import service_account as sa
        info = json.loads(creds_json)
        credentials = sa.Credentials.from_service_account_info(info, scopes=_SCOPES)
    else:
        creds_file = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json")
        credentials = service_account.Credentials.from_service_account_file(
            creds_file, scopes=_SCOPES
        )

    # Impersonate the Workspace admin via Domain-Wide Delegation
    # The raw service account is not authorized as a reseller — the admin is
    delegated = credentials.with_subject(admin_email)
    return build("reseller", "v1", http=authorized_http(delegated), cache_discovery=False)


def _parse_customer(resp: dict) -> GoogleCustomer:
    addr = resp.get("postalAddress") or {}
    return GoogleCustomer(
        customerId=resp.get("customerId", ""),
        customerDomain=resp.get("customerDomain", ""),
        customerType=resp.get("customerType", "domain"),
        alternateEmail=resp.get("alternateEmail", ""),
        customerDomainVerified=resp.get("customerDomainVerified", True),
        postalAddress=GooglePostalAddress(
            contactName=addr.get("contactName", ""),
            organizationName=addr.get("organizationName", ""),
            addressLine1=addr.get("addressLine1", ""),
            locality=addr.get("locality", ""),
            region=addr.get("region", ""),
            postalCode=addr.get("postalCode", ""),
            countryCode=addr.get("countryCode", ""),
        ) if addr else None,
    )


def _parse_subscription(resp: dict) -> GoogleSubscription:
    plan = resp.get("plan", {})
    seats = resp.get("seats", {})
    return GoogleSubscription(
        customerId=resp.get("customerId", ""),
        subscriptionId=resp.get("subscriptionId", ""),
        skuId=resp.get("skuId", ""),
        status=resp.get("status", "ACTIVE"),
        suspensionReasons=resp.get("suspensionReasons", []),
        billingMethod=resp.get("billingMethod", "ONLINE"),
        customerDomain=resp.get("customerDomain", ""),
        skuName=resp.get("skuName", ""),
        creationTime=str(resp.get("creationTime", "")),
        plan=GoogleSubscriptionPlan(
            planName=plan.get("planName", "TRIAL"),
            isCommitmentPlan=plan.get("isCommitmentPlan", False),
        ),
        seats=GoogleSubscriptionSeats(
            numberOfSeats=_seat_count(plan, seats),
            licensedNumberOfSeats=seats.get("licensedNumberOfSeats", 0),
        ),
    )


def _seat_count(plan: dict, seats: dict) -> int:
    """The licence count of a subscription, read from the field that means it for that plan.

    ANNUAL (commitment) plans: numberOfSeats is what was bought. Google also reports
    maximumNumberOfSeats there, which is only the cap (300), so it must NOT be used: taking the
    larger of the two made every annual domain look like it had 300 licences, which broke
    increases ("can only be reduced"), repeat requests ("already has 300 licences") and refunds.
    FLEXIBLE / TRIAL plans: maximumNumberOfSeats is the licence count.
    """
    number = seats.get("numberOfSeats", 0) or 0
    maximum = seats.get("maximumNumberOfSeats", 0) or 0
    name = str(plan.get("planName", "")).upper()
    if plan.get("isCommitmentPlan") or name.startswith("ANNUAL"):
        return number or seats.get("licensedNumberOfSeats", 0) or 0   # never the 300 cap
    return maximum or number


def _ms_to_iso(value) -> str:
    """Google sends times as epoch milliseconds (a string); "" when absent or unreadable."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


class GoogleResellerService(ResellerService):
    """Real Google Workspace Reseller API adapter."""

    def __init__(self) -> None:
        # googleapiclient service objects are not thread-safe: one per worker thread.
        self._local = threading.local()
        self._service = _build_service()
        admin_email = os.getenv("GOOGLE_ADMIN_EMAIL", "")
        logger.info("google_reseller_initialized", delegated_as=admin_email)

    @property
    def _service(self):
        svc = getattr(self._local, "service", None)
        if svc is None:
            svc = self._local.service = _build_service()
        return svc

    @_service.setter
    def _service(self, value) -> None:
        self._local.service = value

    def _execute_with_retry(self, request_fn, max_retries: int = 3):
        """Execute a Google API request with retry on SSL/connection errors.
        
        httplib2 on Windows can drop connections with 'EOF occurred in violation
        of protocol'. We rebuild the service to get a fresh connection on retry.
        """
        import time
        last_error = None
        for attempt in range(max_retries):
            try:
                return request_fn(self._service)
            except HttpError:
                raise  # Don't retry HTTP-level errors, only connection errors
            except Exception as e:
                err_str = str(e)
                is_ssl = any(x in err_str for x in [
                    'EOF occurred in violation of protocol',
                    'SSLError', 'SSLEOFError',
                    'Connection reset', 'BrokenPipe',
                    'RemoteDisconnected',
                ])
                if is_ssl and attempt < max_retries - 1:
                    wait = 2 ** attempt
                    logger.warning("google_api_ssl_retry",
                                   attempt=attempt + 1,
                                   wait_secs=wait,
                                   error=err_str[:150])
                    time.sleep(wait)
                    self._service = _build_service()  # fresh connection
                    last_error = e
                else:
                    raise
        raise last_error

    async def get_customer(self, customer_id: str) -> GoogleCustomer:
        try:
            resp = self._execute_with_retry(
                lambda svc: svc.customers().get(customerId=customer_id).execute()
            )
            logger.info("google_reseller_get_customer", customer_id=customer_id)
            return _parse_customer(resp)
        except HttpError as e:
            logger.error("google_reseller_get_customer_error", customer_id=customer_id, status=e.status_code, error=str(e))
            raise

    async def get_customer_by_domain(self, domain: str) -> Optional[GoogleCustomer]:
        """Look up a customer by primary domain.
        
        The Google Reseller API accepts the primary domain as the customerId,
        so we can call customers.get(customerId=domain) directly.
        Returns None if the domain is not yet registered.
        """
        try:
            resp = self._execute_with_retry(
                lambda svc: svc.customers().get(customerId=domain).execute()
            )
            logger.info("google_reseller_domain_found", domain=domain, customer_id=resp.get("customerId"))
            return _parse_customer(resp)
        except HttpError as e:
            if e.status_code in (404, 412):
                logger.info("google_reseller_domain_not_found", domain=domain)
                return None
            logger.error("google_reseller_get_by_domain_error", domain=domain, status=e.status_code, error=str(e))
            raise

    async def create_customer(
        self, request: GoogleCreateCustomerRequest
    ) -> GoogleCustomer:
        addr = request.postal_address
        body = {
            "customerDomain": request.customer_domain,
            "customerType": request.customer_type,
            "alternateEmail": request.alternate_email,
            "postalAddress": {
                "contactName": addr.contact_name,
                "organizationName": addr.organization_name,
                "addressLine1": addr.address_line1,
                "locality": addr.locality,
                "region": addr.region,
                "postalCode": addr.postal_code,
                "countryCode": addr.country_code,
            },
        }
        try:
            resp = self._execute_with_retry(
                lambda svc: svc.customers().insert(body=body).execute()
            )
            logger.info("google_reseller_customer_created",
                        customer_id=resp.get("customerId"),
                        domain=request.customer_domain)
            return _parse_customer(resp)
        except HttpError as e:
            logger.error("google_reseller_create_customer_error",
                         domain=request.customer_domain,
                         status=e.status_code,
                         error=str(e))
            raise

    async def get_subscription(
        self, customer_id: str, subscription_id: str
    ) -> GoogleSubscription:
        try:
            resp = (
                self._service.subscriptions()
                .get(customerId=customer_id, subscriptionId=subscription_id)
                .execute()
            )
            return _parse_subscription(resp)
        except HttpError as e:
            logger.error("google_reseller_get_subscription_error", customer_id=customer_id, error=str(e))
            raise

    async def create_subscription(
        self, customer_id: str, request: GoogleCreateSubscriptionRequest
    ) -> GoogleSubscription:
        plan_name = request.plan.plan_name.upper()
        num_seats = request.seats.number_of_seats

        # TRIAL/FLEXIBLE are sized by maximumNumberOfSeats; ANNUAL plans by numberOfSeats.
        # Sending numberOfSeats for FLEXIBLE is rejected: "The seats provided are not valid".
        # Do NOT include 'kind' in seats — it causes a 400 badRequest
        if plan_name in ("TRIAL", "FLEXIBLE"):
            seats_body = {"maximumNumberOfSeats": num_seats}
        else:
            seats_body = {"numberOfSeats": num_seats}

        # customerId must be in the body (path param alone is not enough)
        body = {
            "customerId": customer_id,
            "skuId": request.sku_id,
            "plan": {"planName": plan_name},
            "seats": seats_body,
        }
        try:
            resp = self._execute_with_retry(
                lambda svc: svc.subscriptions().insert(
                    customerId=customer_id, body=body
                ).execute()
            )
            logger.info("google_reseller_subscription_created",
                        customer_id=customer_id,
                        subscription_id=resp.get("subscriptionId"),
                        sku=request.sku_id,
                        plan=plan_name,
                        seats=num_seats)
            return _parse_subscription(resp)
        except HttpError as e:
            if e.status_code == 409:
                # The subscription already exists, usually because an earlier attempt of this
                # same insert reached Google but its reply was lost and it was retried. Raise
                # the typed error so the caller looks it up and counts it, instead of marking
                # the order FAILED (and refunding the licences) while Google bills it.
                logger.warning("google_reseller_subscription_already_exists",
                               customer_id=customer_id, sku=request.sku_id, plan=plan_name)
                raise SubscriptionAlreadyExistsError(
                    f"Subscription for SKU {request.sku_id} already exists for {customer_id}"
                ) from e
            logger.error("google_reseller_create_subscription_error",
                         customer_id=customer_id,
                         plan=plan_name,
                         status=e.status_code,
                         error=str(e))
            raise

    async def change_seats(
        self,
        customer_id: str,
        subscription_id: str,
        request: GoogleChangSeatsRequest,
        plan_name: Optional[str] = None,
    ) -> GoogleSubscription:
        seats = request.seats.number_of_seats
        plan = (plan_name or "").upper()
        # TRIAL/FLEXIBLE are capped by maximumNumberOfSeats; annual plans by numberOfSeats.
        if plan in ("TRIAL", "FLEXIBLE"):
            body = {"maximumNumberOfSeats": seats}
        elif plan.startswith("ANNUAL"):
            body = {"numberOfSeats": seats}
        else:
            body = {"numberOfSeats": seats, "maximumNumberOfSeats": seats}
        try:
            resp = (
                self._service.subscriptions()
                .changeSeats(customerId=customer_id, subscriptionId=subscription_id, body=body)
                .execute()
            )
            return _parse_subscription(resp)
        except HttpError as e:
            logger.error("google_reseller_change_seats_error", customer_id=customer_id, error=str(e))
            raise

    async def suspend_subscription(self, customer_id: str, subscription_id: str) -> GoogleSubscription:
        try:
            resp = self._execute_with_retry(
                lambda svc: svc.subscriptions()
                .suspend(customerId=customer_id, subscriptionId=subscription_id)
                .execute()
            )
            logger.info("google_reseller_subscription_suspended", customer_id=customer_id, subscription_id=subscription_id)
            return _parse_subscription(resp)
        except HttpError as e:
            logger.error("google_reseller_suspend_error", customer_id=customer_id, status=e.status_code, error=str(e))
            raise

    async def activate_subscription(self, customer_id: str, subscription_id: str) -> GoogleSubscription:
        try:
            resp = self._execute_with_retry(
                lambda svc: svc.subscriptions()
                .activate(customerId=customer_id, subscriptionId=subscription_id)
                .execute()
            )
            logger.info("google_reseller_subscription_activated", customer_id=customer_id, subscription_id=subscription_id)
            return _parse_subscription(resp)
        except HttpError as e:
            logger.error("google_reseller_activate_error", customer_id=customer_id, status=e.status_code, error=str(e))
            raise

    async def transfer_to_google(self, customer_id: str, subscription_ids: List[str]) -> None:
        # deletionType="cancel" is no longer supported for Google Workspace subscriptions.
        def request(svc, sid):
            return svc.subscriptions().delete(
                customerId=customer_id, subscriptionId=sid, deletionType="transfer_to_direct"
            )

        try:
            if len(subscription_ids) == 1:
                self._execute_with_retry(lambda svc: request(svc, subscription_ids[0]).execute())
            else:
                # Google requires a customer's subscriptions to be transferred together in one batch.
                errors: List[Exception] = []

                def collect(_request_id, _response, exception):
                    if exception is not None:
                        errors.append(exception)

                def run_batch(svc):
                    batch = svc.new_batch_http_request(callback=collect)
                    for sid in subscription_ids:
                        batch.add(request(svc, sid))
                    batch.execute()

                self._execute_with_retry(run_batch)
                if errors:
                    raise errors[0]
            logger.info("google_reseller_transferred_to_google", customer_id=customer_id,
                        subscription_ids=subscription_ids)
        except HttpError as e:
            logger.error("google_reseller_transfer_error", customer_id=customer_id, status=e.status_code, error=str(e))
            raise

    async def change_plan(
        self,
        customer_id: str,
        subscription_id: str,
        request: GoogleChangePlanRequest,
    ) -> GoogleSubscription:
        body = {"planName": request.plan_name}
        try:
            resp = (
                self._service.subscriptions()
                .changePlan(customerId=customer_id, subscriptionId=subscription_id, body=body)
                .execute()
            )
            return _parse_subscription(resp)
        except HttpError as e:
            logger.error("google_reseller_change_plan_error", customer_id=customer_id, error=str(e))
            raise

    def iter_all_subscriptions(self) -> Iterator[Dict[str, Any]]:
        """Read-only walk over every subscription on the reseller account, 100 per page."""
        import time

        token: Optional[str] = None
        rate_limit_retries = 0
        while True:
            try:
                resp = self._execute_with_retry(
                    lambda svc: svc.subscriptions().list(maxResults=100, pageToken=token).execute()
                )
            except HttpError as e:
                limited = e.resp.status == 429 or (e.resp.status == 403 and "quota" in str(e).lower())
                if limited and rate_limit_retries < 5:
                    rate_limit_retries += 1
                    logger.warning("google_reseller_report_rate_limited", retry=rate_limit_retries)
                    time.sleep(20)
                    continue
                logger.error("google_reseller_report_list_error", error=str(e)[:300])
                raise
            rate_limit_retries = 0
            for s in resp.get("subscriptions", []):
                plan = s.get("plan", {})
                seats = s.get("seats", {})
                interval = plan.get("commitmentInterval", {})
                yield {
                    "customer_id": s.get("customerId", ""),
                    "subscription_id": s.get("subscriptionId", ""),
                    "domain": (s.get("customerDomain") or "").lower(),
                    "sku_id": s.get("skuId", ""),
                    "sku_name": s.get("skuName", ""),
                    "plan": plan.get("planName", ""),
                    "status": s.get("status", ""),
                    "suspension_reasons": s.get("suspensionReasons", []) or [],
                    "seats": _seat_count(plan, seats),
                    "assigned_seats": seats.get("licensedNumberOfSeats", 0) or 0,
                    "created": _ms_to_iso(s.get("creationTime")),
                    "term_start": _ms_to_iso(interval.get("startTime")),
                    "term_end": _ms_to_iso(interval.get("endTime")),
                    "renewal_type": (s.get("renewalSettings") or {}).get("renewalType", ""),
                }
            token = resp.get("nextPageToken")
            if not token:
                return

    async def list_subscriptions(
        self, customer_id: str
    ) -> List[GoogleSubscription]:
        try:
            resp = (
                self._service.subscriptions()
                .list(customerId=customer_id)
                .execute()
            )
            return [_parse_subscription(s) for s in resp.get("subscriptions", [])]
        except HttpError as e:
            logger.error("google_reseller_list_subscriptions_error", customer_id=customer_id, error=str(e))
            raise
