"""Smoke tests for the account URL surface."""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse


if TYPE_CHECKING:
    from django.test import Client


@pytest.mark.django_db
def test_anonymous_visitor_reaches_the_logout_page(client: Client) -> None:
    """The logout URL is the one pattern no other test requests.

    ``docs/reference/endpoints.md`` cites a test for every named URL pattern, so this keeps the row
    honest. ``account_logout`` carries ``login_not_required``, so the middleware lets an anonymous
    visitor through and allauth renders its confirmation page instead of the login form.
    """
    response = client.get(reverse("account_logout"))

    assert response.status_code == HTTPStatus.OK
