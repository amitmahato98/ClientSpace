import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import OrganizationMembership
from .models import OrganizationSubscription, PlanPayment, PaymentRequest

logger = logging.getLogger(__name__)

PLAN_CATALOG = {
    OrganizationSubscription.Plan.STARTER: {
        "name": "Starter",
        "price": Decimal("0.00"),
        "client_limit": 3,
        "seat_limit": 1,
        "invoice_limit": 5,
        "features": [
            "3 clients",
            "1 team seat",
            "5 payment requests each month",
        ],
    },
    OrganizationSubscription.Plan.PRO: {
        "name": "Pro",
        "price": Decimal("999.00"),
        "client_limit": None,
        "seat_limit": 5,
        "invoice_limit": None,
        "features": [
            "Unlimited clients and payment requests",
            "Up to 5 team seats",
            "Custom organization branding",
            "Priority support",
        ],
    },
    OrganizationSubscription.Plan.BUSINESS: {
        "name": "Business",
        "price": Decimal("2499.00"),
        "client_limit": None,
        "seat_limit": 20,
        "invoice_limit": None,
        "features": [
            "Unlimited clients and payment requests",
            "Up to 20 team seats",
            "White-label portal",
            "Dedicated support",
        ],
    },
}

PLAN_ORDER = {
    OrganizationSubscription.Plan.STARTER: 0,
    OrganizationSubscription.Plan.PRO: 1,
    OrganizationSubscription.Plan.BUSINESS: 2,
}

FEATURE_LABELS = {
    "clients": "More than 3 clients",
    "seats": "Additional team seats",
    "invoices": "More than 5 payment requests this month",
    "branding": "Custom organization branding",
    "white_label": "White-label client portal",
}


def esewa_is_configured():
    environment = getattr(settings, "ESEWA_ENV", "uat").lower()
    return bool(
        getattr(settings, "ESEWA_SECRET_KEY", "")
        and getattr(settings, "ESEWA_PRODUCT_CODE", "") == "EPAYTEST"
        and environment == "uat"
    )


def khalti_is_configured():
    return bool(
        getattr(settings, "KHALTI_SECRET_KEY", "")
        and getattr(settings, "KHALTI_ENV", "sandbox").lower() == "sandbox"
    )


class EsewaError(Exception):
    """Raised when eSewa configuration or a gateway response is invalid."""


class KhaltiError(Exception):
    """Raised when Khalti sandbox configuration or a response is invalid."""


class PlanLimitReached(Exception):
    def __init__(self, quota):
        self.quota = quota
        super().__init__(quota)


def get_subscription(organization):
    subscription, _ = OrganizationSubscription.objects.get_or_create(
        organization=organization,
    )
    return subscription


def get_active_plan(organization):
    subscription = get_subscription(organization)
    if (
        subscription.plan != OrganizationSubscription.Plan.STARTER
        and (
            not subscription.expires_at
            or subscription.expires_at <= timezone.now()
        )
    ):
        return OrganizationSubscription.Plan.STARTER
    return subscription.plan


def get_usage(organization):
    from staff.models import Staff

    local_now = timezone.localtime(timezone.now())
    month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    manager_seats = OrganizationMembership.objects.filter(
        organization=organization,
        role=OrganizationMembership.Role.MANAGER,
    ).count()
    staff_seats = Staff.objects.filter(organization=organization).count()

    return {
        "clients": OrganizationMembership.objects.filter(
            organization=organization,
            role=OrganizationMembership.Role.CLIENT,
        ).count(),
        "seats": manager_seats + staff_seats,
        "invoices": PaymentRequest.objects.filter(
            project__organization=organization,
            created_at__gte=month_start,
        ).count(),
    }


def get_plan_context(organization):
    plan_key = get_active_plan(organization)
    subscription = get_subscription(organization)
    usage = get_usage(organization)
    plan = PLAN_CATALOG[plan_key]
    return {
        "current_plan_key": plan_key,
        "current_plan": plan,
        "subscription": subscription,
        "usage": usage,
        "plan_cards": [
            {
                "key": key,
                **details,
                "current": key == plan_key,
                "available": PLAN_ORDER[key] > PLAN_ORDER[plan_key],
            }
            for key, details in PLAN_CATALOG.items()
        ],
    }


def limit_reached(organization, quota, additional=1):
    plan = PLAN_CATALOG[get_active_plan(organization)]
    limit_name = {
        "clients": "client_limit",
        "seats": "seat_limit",
        "invoices": "invoice_limit",
    }[quota]
    limit = plan[limit_name]
    if limit is None:
        return False
    return get_usage(organization)[quota] + additional > limit


def has_plan_feature(organization, feature):
    required_plan = {
        "branding": OrganizationSubscription.Plan.PRO,
        "white_label": OrganizationSubscription.Plan.BUSINESS,
    }[feature]
    return PLAN_ORDER[get_active_plan(organization)] >= PLAN_ORDER[required_plan]


def make_purchase_order_id():
    return f"CS-{secrets.token_hex(16)}"


def _esewa_configuration():
    environment = getattr(settings, "ESEWA_ENV", "uat").lower()
    secret_key = getattr(settings, "ESEWA_SECRET_KEY", "")
    product_code = getattr(settings, "ESEWA_PRODUCT_CODE", "")
    if environment != "uat":
        raise EsewaError("Only eSewa UAT is enabled for this project.")
    if product_code != "EPAYTEST":
        raise EsewaError("eSewa UAT requires ESEWA_PRODUCT_CODE=EPAYTEST.")
    if not secret_key:
        raise EsewaError(
            "Set the eSewa UAT signing key in ESEWA_SECRET_KEY."
        )
    return secret_key, product_code


def _esewa_form_url():
    return "https://rc-epay.esewa.com.np/api/epay/main/v2/form"


def initiate_esewa_payment(payment, success_url, failure_url):
    secret_key, product_code = _esewa_configuration()
    try:
        parsed_urls = [urlparse(url) for url in (success_url, failure_url)]
    except ValueError as exc:
        raise EsewaError("eSewa requires valid success and failure URLs.") from exc
    if any(url.scheme not in {"http", "https"} or not url.netloc for url in parsed_urls):
        raise EsewaError("eSewa requires absolute HTTP callback URLs.")

    amount = f"{payment.amount:.2f}"
    transaction_uuid = payment.purchase_order_id
    signed_field_names = "total_amount,transaction_uuid,product_code"
    signing_message = (
        f"total_amount={amount},transaction_uuid={transaction_uuid},"
        f"product_code={product_code}"
    )
    signature = base64.b64encode(
        hmac.new(secret_key.encode("utf-8"), signing_message.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    fields = {
        "amount": amount,
        "tax_amount": "0.00",
        "total_amount": amount,
        "transaction_uuid": transaction_uuid,
        "product_code": product_code,
        "product_service_charge": "0.00",
        "product_delivery_charge": "0.00",
        "success_url": success_url,
        "failure_url": failure_url,
        "signed_field_names": signed_field_names,
        "signature": signature,
    }

    payment.gateway_payment_id = transaction_uuid
    payment.save(update_fields=["gateway_payment_id", "updated_at"])
    return {"form_url": _esewa_form_url(), "fields": fields}


def _esewa_signature(data, secret_key):
    signed_fields = data.get("signed_field_names", "")
    if not isinstance(signed_fields, str) or not signed_fields:
        raise EsewaError("The eSewa response is missing its signed field list.")

    field_names = signed_fields.split(",")
    if len(field_names) != len(set(field_names)) or any(
        not name or name not in data for name in field_names
    ):
        raise EsewaError("The eSewa response contains an invalid signed field list.")

    message = ",".join(f"{name}={data[name]}" for name in field_names)
    return base64.b64encode(
        hmac.new(secret_key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")


def _amount_value(value):
    try:
        return Decimal(str(value).replace(",", "")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise EsewaError("eSewa returned an invalid amount.")


def decode_esewa_response(encoded_response):
    if len(encoded_response) > 20000:
        raise EsewaError("The eSewa response is too large.")
    try:
        decoded = base64.b64decode(
            encoded_response.replace(" ", "+"),
            validate=True,
        )
        response_data = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EsewaError("Could not read the eSewa payment response.") from exc
    if not isinstance(response_data, dict):
        raise EsewaError("eSewa returned an invalid payment response.")
    return response_data


def lookup_esewa_payment(payment):
    _, product_code = _esewa_configuration()
    endpoint = "https://rc.esewa.com.np/api/epay/transaction/status/"
    query = urlencode({
        "product_code": product_code,
        "total_amount": f"{payment.amount:.2f}",
        "transaction_uuid": payment.purchase_order_id,
    })
    request = Request(f"{endpoint}?{query}", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise EsewaError(f"eSewa status check failed ({exc.code}).") from exc
    except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EsewaError("Could not verify the transaction with eSewa.") from exc
    if not isinstance(result, dict):
        raise EsewaError("eSewa returned an invalid transaction status.")
    return result


def verify_esewa_payment(payment, encoded_response):
    if payment.gateway != PlanPayment.Gateway.ESEWA:
        raise EsewaError("This payment was not initiated with eSewa.")
    secret_key, product_code = _esewa_configuration()
    response_data = decode_esewa_response(encoded_response)
    if not {"status", "total_amount", "transaction_uuid", "product_code"}.issubset(
        set(response_data.get("signed_field_names", "").split(","))
    ):
        raise EsewaError("The eSewa response does not sign all required payment fields.")
    expected_signature = _esewa_signature(response_data, secret_key)
    signature = response_data.get("signature")
    if not isinstance(signature, str) or not hmac.compare_digest(signature, expected_signature):
        raise EsewaError("The eSewa response signature is invalid.")

    if (
        response_data.get("status") != "COMPLETE"
        or response_data.get("transaction_uuid") != payment.purchase_order_id
        or response_data.get("product_code") != product_code
        or _amount_value(response_data.get("total_amount")) != payment.amount
    ):
        raise EsewaError("The eSewa response does not match this plan payment.")

    status = lookup_esewa_payment(payment)
    if (
        status.get("status") != "COMPLETE"
        or status.get("transaction_uuid") != payment.purchase_order_id
        or status.get("product_code") != product_code
        or _amount_value(status.get("total_amount")) != payment.amount
    ):
        raise EsewaError("eSewa has not confirmed this payment and amount.")

    return status.get("ref_id") or response_data.get("transaction_code") or payment.purchase_order_id


def _khalti_configuration():
    environment = getattr(settings, "KHALTI_ENV", "sandbox").lower()
    secret_key = getattr(settings, "KHALTI_SECRET_KEY", "")
    if environment != "sandbox":
        raise KhaltiError("Only Khalti sandbox checkout is enabled for this project.")
    if not secret_key:
        raise KhaltiError(
            "Set the Khalti sandbox merchant key in KHALTI_SECRET_KEY."
        )
    return secret_key


def _khalti_api_request(endpoint, payload):
    secret_key = _khalti_configuration()
    request = Request(
        f"https://dev.khalti.com/api/v2/{endpoint}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"key {secret_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            response_body = response.read(64 * 1024 + 1)
        if len(response_body) > 64 * 1024:
            raise KhaltiError("Khalti returned an oversized response.")
        result = json.loads(response_body.decode("utf-8"))
    except HTTPError as exc:
        raise KhaltiError(f"Khalti request failed ({exc.code}).") from exc
    except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise KhaltiError("Could not communicate with Khalti sandbox.") from exc
    if not isinstance(result, dict):
        raise KhaltiError("Khalti returned an invalid response.")
    return result


def initiate_khalti_payment(payment, success_url, website_url):
    _khalti_configuration()
    try:
        parsed_urls = [urlparse(url) for url in (success_url, website_url)]
    except ValueError as exc:
        raise KhaltiError("Khalti requires valid return and website URLs.") from exc
    if any(url.scheme not in {"http", "https"} or not url.netloc for url in parsed_urls):
        raise KhaltiError("Khalti requires absolute HTTP callback and website URLs.")

    response = _khalti_api_request("epayment/initiate/", {
        "return_url": success_url,
        "website_url": website_url,
        "amount": int(payment.amount * 100),
        "purchase_order_id": payment.purchase_order_id,
        "purchase_order_name": f"ClientSpace {payment.get_plan_display()} plan",
    })
    pidx = response.get("pidx")
    payment_url = response.get("payment_url")
    try:
        parsed_payment_url = urlparse(payment_url) if isinstance(payment_url, str) else None
        payment_host = parsed_payment_url.hostname if parsed_payment_url else None
    except ValueError as exc:
        raise KhaltiError("Khalti returned an invalid sandbox checkout link.") from exc
    if (
        not isinstance(pidx, str)
        or not pidx
        or len(pidx) > 100
        or parsed_payment_url is None
        or parsed_payment_url.scheme != "https"
        or payment_host != "test-pay.khalti.com"
    ):
        raise KhaltiError("Khalti returned an invalid sandbox checkout link.")

    payment.gateway_payment_id = pidx
    payment.save(update_fields=["gateway_payment_id", "updated_at"])
    return {"pidx": pidx, "payment_url": payment_url}


def lookup_khalti_payment(pidx):
    if not isinstance(pidx, str) or not pidx:
        raise KhaltiError("Khalti payment reference is missing.")
    return _khalti_api_request("epayment/lookup/", {"pidx": pidx})


def _khalti_amount_to_paisa(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise KhaltiError("Khalti returned an invalid amount.") from exc
    if not amount.is_finite() or amount != amount.to_integral_value():
        raise KhaltiError("Khalti returned an invalid amount.")
    return int(amount)


def verify_khalti_payment(payment, pidx, purchase_order_id):
    if payment.gateway != PlanPayment.Gateway.KHALTI:
        raise KhaltiError("This payment was not initiated with Khalti.")
    if (
        not isinstance(pidx, str)
        or pidx != payment.gateway_payment_id
        or purchase_order_id != payment.purchase_order_id
    ):
        raise KhaltiError("The Khalti response does not match this plan payment.")

    status = lookup_khalti_payment(pidx)
    if (
        status.get("pidx") != pidx
        or status.get("status") != "Completed"
        or _khalti_amount_to_paisa(status.get("total_amount"))
        != int(payment.amount * 100)
        or status.get("refunded") is True
    ):
        raise KhaltiError("Khalti has not confirmed this payment and amount.")

    transaction_id = status.get("transaction_id")
    if not isinstance(transaction_id, str) or not transaction_id:
        raise KhaltiError("Khalti did not return a transaction reference.")
    return transaction_id


def confirm_plan_payment(payment, gateway_transaction_id):
    if payment.status == PlanPayment.Status.SUCCESS:
        return payment

    now = timezone.now()
    with transaction.atomic():
        payment = PlanPayment.objects.select_for_update().get(pk=payment.pk)

        if payment.status == PlanPayment.Status.SUCCESS:
            return payment

        if payment.status != PlanPayment.Status.INITIATED:
            raise EsewaError(
                "Only initiated plan payments can be confirmed."
            )

        payment.status = PlanPayment.Status.SUCCESS
        payment.gateway_transaction_id = gateway_transaction_id
        payment.paid_at = now
        payment.save(update_fields=[
            "status", "gateway_transaction_id", "paid_at", "updated_at",
        ])

        subscription, _ = OrganizationSubscription.objects.select_for_update().get_or_create(
            organization=payment.organization,
        )
        subscription_is_active = (
            subscription.plan != OrganizationSubscription.Plan.STARTER
            and subscription.expires_at
            and subscription.expires_at > now
        )
        if (
            not subscription_is_active
            or PLAN_ORDER[payment.plan] >= PLAN_ORDER[subscription.plan]
        ):
            subscription.plan = payment.plan
            subscription.expires_at = now + timedelta(days=30)
            subscription.save(update_fields=["plan", "expires_at", "updated_at"])

    logger.info(
        "Organization plan payment confirmed: order=%s org=%s plan=%s",
        payment.purchase_order_id, payment.organization_id, payment.plan,
    )
    return payment
