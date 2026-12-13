"""Seat counts read from Google's subscription JSON (the 300 cap must never be taken as the count)."""

from __future__ import annotations

from app.adapters.google.google_reseller import _parse_subscription


def _sub(plan_name, seats, commitment=False):
    return _parse_subscription({
        "customerId": "C1", "subscriptionId": "S1", "skuId": "1010020027", "status": "ACTIVE",
        "plan": {"planName": plan_name, "isCommitmentPlan": commitment},
        "seats": seats,
    })


def test_annual_uses_number_of_seats_not_the_300_cap():
    sub = _sub("ANNUAL_MONTHLY_PAY", {"numberOfSeats": 5, "maximumNumberOfSeats": 300, "licensedNumberOfSeats": 5}, True)
    assert sub.seats.number_of_seats == 5


def test_plain_annual_plan_name_also_uses_number_of_seats():
    assert _sub("ANNUAL", {"numberOfSeats": 1, "maximumNumberOfSeats": 300}).seats.number_of_seats == 1


def test_commitment_flag_alone_is_enough():
    assert _sub("SOMETHING_NEW", {"numberOfSeats": 7, "maximumNumberOfSeats": 300}, True).seats.number_of_seats == 7


def test_annual_without_number_falls_back_to_licensed_never_the_cap():
    sub = _sub("ANNUAL_YEARLY_PAY", {"maximumNumberOfSeats": 300, "licensedNumberOfSeats": 3}, True)
    assert sub.seats.number_of_seats == 3


def test_flexible_uses_maximum_number_of_seats():
    assert _sub("FLEXIBLE", {"maximumNumberOfSeats": 10, "licensedNumberOfSeats": 2}).seats.number_of_seats == 10


def test_trial_uses_maximum_number_of_seats():
    assert _sub("TRIAL", {"maximumNumberOfSeats": 3}).seats.number_of_seats == 3


def test_flexible_falls_back_to_number_of_seats():
    assert _sub("FLEXIBLE", {"numberOfSeats": 4}).seats.number_of_seats == 4


# --- Google 409 on subscription create (the licences were counted as failed though Google billed them) ---

import asyncio

import httplib2
import pytest
from googleapiclient.errors import HttpError

from app.adapters.google.google_reseller import GoogleResellerService
from app.core.exceptions import SubscriptionAlreadyExistsError
from app.models.google_api import (
    GoogleCreateSubscriptionRequest, GoogleSubscriptionPlan, GoogleSubscriptionSeats,
)


def _adapter_raising(status):
    svc = GoogleResellerService.__new__(GoogleResellerService)

    def boom(_fn):
        raise HttpError(httplib2.Response({"status": status}), b'{"error": {"message": "x"}}')

    svc._execute_with_retry = boom
    return svc


def _create(svc):
    req = GoogleCreateSubscriptionRequest(
        skuId="1010020027", plan=GoogleSubscriptionPlan(planName="FLEXIBLE"),
        seats=GoogleSubscriptionSeats(numberOfSeats=5, licensedNumberOfSeats=5), customerDomain="a.com",
    )
    return asyncio.run(svc.create_subscription("C1", req))


def test_409_on_create_is_reported_as_already_exists():
    with pytest.raises(SubscriptionAlreadyExistsError):
        _create(_adapter_raising(409))


def test_other_google_errors_still_raise_as_is():
    with pytest.raises(HttpError):
        _create(_adapter_raising(400))


def test_subscription_created_but_reply_lost_is_found_and_counted():
    """Google created the subscription but the reply was lost, so the retry got 409.
    The order must use that subscription and count its licences, not fail."""
    from types import SimpleNamespace

    from app.adapters.mock.mock_reseller import MockResellerService
    from app.models.google_api import GoogleCreateCustomerRequest, GooglePostalAddress
    from app.services.provisioning_service import ProvisioningService

    google = MockResellerService()
    cust = asyncio.run(google.create_customer(GoogleCreateCustomerRequest(
        customerDomain="lost.com", customerType="domain", alternateEmail="a@b.com",
        postalAddress=GooglePostalAddress(contactName="A", organizationName="A", addressLine1="1",
                                          locality="X", region="Y", postalCode="1", countryCode="IN"))))
    real_create = google.create_subscription

    async def create_then_409(customer_id, request):
        await real_create(customer_id, request)
        raise SubscriptionAlreadyExistsError("already exists")  # no id, as the real adapter sends

    google.create_subscription = create_then_409
    svc = ProvisioningService.__new__(ProvisioningService)
    svc._reseller, svc._job_repo = google, None
    req = SimpleNamespace(sku_id="1010020027", plan="FLEXIBLE", license_count=3, primary_domain="lost.com")
    sub, added = asyncio.run(svc._ensure_subscription_with_batching(cust.customer_id, req))
    assert sub.subscription_id and sub.seats.number_of_seats == 3
    assert added == 3
