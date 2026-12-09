"""
Abstract interface for the Google Workspace Reseller API.

Concrete implementations:
  - MockResellerService  (app.adapters.mock.mock_reseller)
  - GoogleResellerService (app.adapters.google.google_reseller)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, Iterator, List, Optional

from app.models.google_api import (
    GoogleChangePlanRequest,
    GoogleChangSeatsRequest,
    GoogleCreateCustomerRequest,
    GoogleCreateSubscriptionRequest,
    GoogleCustomer,
    GoogleSubscription,
)


class ResellerService(ABC):
    """Interface for Reseller API operations."""

    @abstractmethod
    async def get_customer(self, customer_id: str) -> GoogleCustomer:
        """Retrieve a customer by ID."""
        ...

    @abstractmethod
    async def get_customer_by_domain(self, domain: str) -> Optional[GoogleCustomer]:
        """Retrieve a customer by domain. Returns None if not found."""
        ...

    @abstractmethod
    async def create_customer(
        self, request: GoogleCreateCustomerRequest
    ) -> GoogleCustomer:
        """Create a new customer."""
        ...

    @abstractmethod
    async def get_subscription(
        self, customer_id: str, subscription_id: str
    ) -> GoogleSubscription:
        """Retrieve a subscription."""
        ...

    @abstractmethod
    async def create_subscription(
        self, customer_id: str, request: GoogleCreateSubscriptionRequest
    ) -> GoogleSubscription:
        """Create a new subscription for a customer."""
        ...

    @abstractmethod
    async def change_seats(
        self,
        customer_id: str,
        subscription_id: str,
        request: GoogleChangSeatsRequest,
        plan_name: Optional[str] = None,
    ) -> GoogleSubscription:
        """Change seat count on a subscription."""
        ...

    @abstractmethod
    async def suspend_subscription(self, customer_id: str, subscription_id: str) -> GoogleSubscription:
        """Suspend a subscription (service stops, subscription is kept)."""
        ...

    @abstractmethod
    async def activate_subscription(self, customer_id: str, subscription_id: str) -> GoogleSubscription:
        """Reactivate a suspended subscription."""
        ...

    @abstractmethod
    async def transfer_to_google(self, customer_id: str, subscription_ids: List[str]) -> None:
        """Hand the subscriptions over to Google (deletionType=transfer_to_direct).

        The customer moves to direct billing with Google and the reseller stops being billed.
        Google requires all of a customer's subscriptions to be transferred in one batch.
        """
        ...

    @abstractmethod
    async def change_plan(
        self, customer_id: str, subscription_id: str, request: GoogleChangePlanRequest
    ) -> GoogleSubscription:
        """Change the plan on a subscription."""
        ...

    @abstractmethod
    async def list_subscriptions(
        self, customer_id: str
    ) -> List[GoogleSubscription]:
        """List all subscriptions for a customer."""
        ...

    @abstractmethod
    def iter_all_subscriptions(self) -> Iterator[Dict[str, Any]]:
        """Every subscription on the reseller account (read-only, blocking, paginated), one dict
        each: customer_id, subscription_id, domain, sku_id, sku_name, plan, status,
        suspension_reasons (list), seats, assigned_seats, created, term_start, term_end,
        renewal_type. Dates are ISO strings, or "" when Google gives none."""
        ...
