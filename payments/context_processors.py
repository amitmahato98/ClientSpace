from django.utils import timezone

from accounts.models import OrganizationMembership
from .models import OrganizationSubscription


def client_portal_branding(request):
    if not request.user.is_authenticated or not request.user.is_client:
        return {}

    membership = (
        OrganizationMembership.objects
        .filter(
            user=request.user,
            role=OrganizationMembership.Role.CLIENT,
            organization__subscription__plan__in=[
                OrganizationSubscription.Plan.PRO,
                OrganizationSubscription.Plan.BUSINESS,
            ],
            organization__subscription__expires_at__gt=timezone.now(),
        )
        .select_related("organization", "organization__subscription")
        .first()
    )
    if not membership:
        return {}

    return {
        "branded_client_organization": membership.organization,
        "white_label_enabled": (
            membership.organization.subscription.plan
            == OrganizationSubscription.Plan.BUSINESS
        ),
    }
