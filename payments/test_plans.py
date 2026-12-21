import base64
import hashlib
import hmac
import json
from decimal import Decimal
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Organization, OrganizationMembership
from . import plans
from .context_processors import client_portal_branding
from .models import OrganizationSubscription, PaymentRequest, PlanPayment
from projects.models import Project
from staff.models import Staff

User = get_user_model()


def esewa_response_data(payment, secret="sandbox-secret", amount=None, status="COMPLETE"):
    data = {
        "transaction_code": "esewa-transaction-1",
        "status": status,
        "total_amount": amount or f"{payment.amount:.2f}",
        "transaction_uuid": payment.purchase_order_id,
        "product_code": "EPAYTEST",
        "signed_field_names": (
            "transaction_code,status,total_amount,transaction_uuid,product_code,signed_field_names"
        ),
    }
    signed_values = ",".join(
        f"{field}={data[field]}" for field in data["signed_field_names"].split(",")
    )
    data["signature"] = base64.b64encode(
        hmac.new(secret.encode(), signed_values.encode(), hashlib.sha256).digest()
    ).decode()
    return base64.b64encode(json.dumps(data).encode()).decode()


class OrganizationPlanTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(
            username="plan_owner",
            email="owner@example.test",
            password="test-password",
            role=User.Role.MANAGER,
        )
        self.organization = Organization.objects.create(
            name="Plan Test Workspace",
            created_by=self.manager,
        )
        OrganizationMembership.objects.create(
            user=self.manager,
            organization=self.organization,
            role=OrganizationMembership.Role.MANAGER,
        )
        self.client.force_login(self.manager)

    def test_starter_limits_are_enforced_by_usage(self):
        self.assertFalse(plans.limit_reached(self.organization, "clients"))
        for index in range(3):
            user = User.objects.create_user(
                username=f"client_{index}",
                email=f"client{index}@example.test",
                password="test-password",
                role=User.Role.CLIENT,
            )
            OrganizationMembership.objects.create(
                user=user,
                organization=self.organization,
                role=OrganizationMembership.Role.CLIENT,
            )

        self.assertTrue(plans.limit_reached(self.organization, "clients"))
        self.assertEqual(plans.get_usage(self.organization)["clients"], 3)

    def test_staff_and_payment_request_limits_count_existing_records(self):
        client_user = User.objects.create_user(
            username="invoice_client",
            email="invoice-client@example.test",
            password="test-password",
            role=User.Role.CLIENT,
        )
        OrganizationMembership.objects.create(
            user=client_user,
            organization=self.organization,
            role=OrganizationMembership.Role.CLIENT,
        )
        project = Project.objects.create(
            name="Invoice quota project",
            organization=self.organization,
            client=client_user,
            created_by=self.manager,
        )
        for index in range(5):
            PaymentRequest.objects.create(
                project=project,
                client=client_user,
                created_by=self.manager,
                title=f"Request {index}",
                amount=Decimal("10.00"),
            )
        Staff.objects.create(
            organization=self.organization,
            created_by=self.manager,
            first_name="Pending",
            last_name="Invite",
            email="invite@example.test",
            role="Developer",
        )

        self.assertTrue(plans.limit_reached(self.organization, "seats"))
        self.assertTrue(plans.limit_reached(self.organization, "invoices"))

    def test_staff_invitation_is_redirected_to_fullscreen_upgrade_at_seat_limit(self):
        response = self.client.get(reverse("add_staff"))

        self.assertRedirects(
            response,
            "/payments/upgrade/?feature=seats",
            fetch_redirect_response=False,
        )

    def test_custom_organization_branding_requires_a_paid_plan(self):
        response = self.client.post(reverse("sett:settings"), {
            "action": "organization",
            "logo": SimpleUploadedFile("logo.png", b"image-data", content_type="image/png"),
        })

        self.assertRedirects(
            response,
            "/payments/upgrade/?feature=branding",
            fetch_redirect_response=False,
        )
        self.organization.refresh_from_db()
        self.assertFalse(self.organization.logo)

    def test_business_plan_applies_white_label_to_client_portal(self):
        client_user = User.objects.create_user(
            username="portal_client",
            email="portal-client@example.test",
            password="test-password",
            role=User.Role.CLIENT,
        )
        OrganizationMembership.objects.create(
            user=client_user,
            organization=self.organization,
            role=OrganizationMembership.Role.CLIENT,
        )
        OrganizationSubscription.objects.create(
            organization=self.organization,
            plan=OrganizationSubscription.Plan.BUSINESS,
            expires_at=timezone.now() + timedelta(days=5),
        )
        request = RequestFactory().get("/")
        request.user = client_user

        context = client_portal_branding(request)

        self.assertEqual(context["branded_client_organization"], self.organization)
        self.assertTrue(context["white_label_enabled"])
        self.client.force_login(client_user)
        response = self.client.get(reverse("payments:client_payments"))
        self.assertContains(response, '<span class="truncate">Plan Test Workspace</span>', html=True)
        self.assertNotContains(response, "POWERED BY CLIENTSPACE")

    def test_project_creation_cannot_add_a_fourth_starter_client(self):
        for index in range(3):
            user = User.objects.create_user(
                username=f"existing_client_{index}",
                email=f"existing{index}@example.test",
                password="test-password",
                role=User.Role.CLIENT,
            )
            OrganizationMembership.objects.create(
                user=user,
                organization=self.organization,
                role=OrganizationMembership.Role.CLIENT,
            )

        response = self.client.post(reverse("projects:project_create"), {
            "name": "Fourth client project",
            "client_username": "new_limited_client",
            "client_email": "new-limited-client@example.test",
            "status": "PLANNING",
            "priority": "MEDIUM",
            "budget": "0.00",
        })

        self.assertRedirects(
            response,
            "/payments/upgrade/?feature=clients",
            fetch_redirect_response=False,
        )
        self.assertFalse(User.objects.filter(username="new_limited_client").exists())
        self.assertFalse(Project.objects.filter(name="Fourth client project").exists())

    def test_payment_request_creation_is_blocked_at_monthly_limit(self):
        client_user = User.objects.create_user(
            username="limited_client",
            email="limited-client@example.test",
            password="test-password",
            role=User.Role.CLIENT,
        )
        OrganizationMembership.objects.create(
            user=client_user,
            organization=self.organization,
            role=OrganizationMembership.Role.CLIENT,
        )
        project = Project.objects.create(
            name="Limited invoice project",
            organization=self.organization,
            client=client_user,
            created_by=self.manager,
        )
        for index in range(5):
            PaymentRequest.objects.create(
                project=project,
                client=client_user,
                created_by=self.manager,
                title=f"Existing request {index}",
                amount=Decimal("10.00"),
            )

        response = self.client.post(
            reverse("payments:create_payment_request", kwargs={"project_pk": project.pk}),
            {"title": "Over limit", "amount": "10.00"},
        )

        self.assertRedirects(
            response,
            "/payments/upgrade/?feature=invoices",
            fetch_redirect_response=False,
        )
        self.assertEqual(PaymentRequest.objects.filter(project=project).count(), 5)

    def test_upgrade_page_renders_fullscreen_plan_choices(self):
        response = self.client.get(reverse("payments:upgrade"), {"feature": "clients"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "More than 3 clients")
        self.assertContains(response, "is ready when you are.")
        self.assertContains(response, "Business")
        self.assertContains(response, "Khalti sandbox checkout")
        self.assertContains(response, "Sandbox · No real money")

    def test_billing_settings_render_live_plan_and_usage(self):
        response = self.client.get(reverse("sett:settings"), {"tab": "billing"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Current workspace plan")
        self.assertContains(response, "0 / 3")
        self.assertContains(response, "NPR 999")
        self.assertContains(response, "Business")

    def test_expired_paid_subscription_resolves_to_starter(self):
        OrganizationSubscription.objects.create(
            organization=self.organization,
            plan=OrganizationSubscription.Plan.PRO,
            expires_at=timezone.now() - timedelta(days=1),
        )

        self.assertEqual(
            plans.get_active_plan(self.organization),
            OrganizationSubscription.Plan.STARTER,
        )

    @override_settings(ESEWA_SECRET_KEY="", ESEWA_ENV="uat", ESEWA_PRODUCT_CODE="EPAYTEST")
    def test_checkout_is_not_started_without_esewa_key(self):
        response = self.client.post(
            reverse("payments:start_plan_checkout", args=["PRO"]),
        )

        self.assertRedirects(response, "/settings/?tab=billing", fetch_redirect_response=False)
        self.assertFalse(PlanPayment.objects.exists())

    @override_settings(
        ESEWA_SECRET_KEY="production-secret",
        ESEWA_ENV="production",
        ESEWA_PRODUCT_CODE="production-code",
    )
    def test_production_checkout_is_disabled(self):
        response = self.client.post(
            reverse("payments:start_plan_checkout", args=["PRO"]),
        )

        self.assertRedirects(response, "/settings/?tab=billing", fetch_redirect_response=False)
        self.assertFalse(PlanPayment.objects.exists())

    @override_settings(KHALTI_SECRET_KEY="", KHALTI_ENV="sandbox")
    def test_khalti_checkout_is_not_started_without_sandbox_key(self):
        response = self.client.post(
            reverse("payments:start_khalti_plan_checkout", args=["PRO"]),
        )

        self.assertRedirects(response, "/settings/?tab=billing", fetch_redirect_response=False)
        self.assertFalse(PlanPayment.objects.exists())

    @override_settings(KHALTI_SECRET_KEY="sandbox-key", KHALTI_ENV="sandbox")
    @patch("payments.views.plans.initiate_khalti_payment")
    def test_khalti_checkout_redirects_to_sandbox_payment_url(self, initiate):
        initiate.return_value = {
            "pidx": "sandbox-pidx",
            "payment_url": "https://test-pay.khalti.com/?pidx=sandbox-pidx",
        }

        response = self.client.post(
            reverse("payments:start_khalti_plan_checkout", args=["PRO"]),
        )

        payment = PlanPayment.objects.get()
        self.assertRedirects(
            response,
            "https://test-pay.khalti.com/?pidx=sandbox-pidx",
            fetch_redirect_response=False,
        )
        self.assertEqual(payment.gateway, PlanPayment.Gateway.KHALTI)
        self.assertEqual(payment.status, PlanPayment.Status.INITIATED)
        initiate.assert_called_once()

    @override_settings(KHALTI_SECRET_KEY="sandbox-key", KHALTI_ENV="sandbox")
    @patch("payments.plans.urlopen")
    def test_khalti_initiation_posts_paisa_and_saves_pidx(self, mocked_urlopen):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({
            "pidx": "sandbox-pidx",
            "payment_url": "https://test-pay.khalti.com/?pidx=sandbox-pidx",
        }).encode("utf-8")
        mocked_urlopen.return_value = response
        payment = PlanPayment.objects.create(
            organization=self.organization,
            initiated_by=self.manager,
            plan=PlanPayment.Plan.PRO,
            gateway=PlanPayment.Gateway.KHALTI,
            amount=Decimal("999.00"),
            purchase_order_id="test-khalti-initiate",
        )

        result = plans.initiate_khalti_payment(
            payment,
            success_url="http://127.0.0.1:8000/payments/plans/return/",
            website_url="http://127.0.0.1:8000",
        )

        request = mocked_urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        payment.refresh_from_db()
        self.assertEqual(request.full_url, "https://dev.khalti.com/api/v2/epayment/initiate/")
        self.assertEqual(request.get_header("Authorization"), "key sandbox-key")
        self.assertEqual(payload["amount"], 99900)
        self.assertEqual(payload["purchase_order_id"], payment.purchase_order_id)
        self.assertEqual(result["pidx"], "sandbox-pidx")
        self.assertEqual(payment.gateway_payment_id, "sandbox-pidx")

    @override_settings(KHALTI_SECRET_KEY="sandbox-key", KHALTI_ENV="sandbox")
    @patch("payments.views.plans.lookup_khalti_payment")
    def test_khalti_callback_activates_only_after_completed_lookup(self, lookup):
        payment = PlanPayment.objects.create(
            organization=self.organization,
            initiated_by=self.manager,
            plan=PlanPayment.Plan.PRO,
            gateway=PlanPayment.Gateway.KHALTI,
            amount=Decimal("999.00"),
            purchase_order_id="test-khalti-return",
            gateway_payment_id="sandbox-pidx",
        )
        lookup.return_value = {
            "pidx": "sandbox-pidx",
            "total_amount": 99900,
            "status": "Completed",
            "transaction_id": "khalti-transaction",
            "refunded": False,
        }
        self.client.logout()

        response = self.client.get(reverse("payments:plan_payment_return"), {
            "pidx": "sandbox-pidx",
            "purchase_order_id": payment.purchase_order_id,
            "status": "Completed",
        })

        payment.refresh_from_db()
        subscription = OrganizationSubscription.objects.get(organization=self.organization)
        self.assertRedirects(response, "/settings/?tab=billing", fetch_redirect_response=False)
        self.assertEqual(payment.status, PlanPayment.Status.SUCCESS)
        self.assertEqual(payment.gateway_transaction_id, "khalti-transaction")
        self.assertEqual(subscription.plan, OrganizationSubscription.Plan.PRO)
        lookup.assert_called_once_with("sandbox-pidx")

    @override_settings(KHALTI_SECRET_KEY="sandbox-key", KHALTI_ENV="sandbox")
    @patch("payments.views.plans.lookup_khalti_payment")
    def test_khalti_callback_with_wrong_amount_does_not_activate_plan(self, lookup):
        payment = PlanPayment.objects.create(
            organization=self.organization,
            initiated_by=self.manager,
            plan=PlanPayment.Plan.PRO,
            gateway=PlanPayment.Gateway.KHALTI,
            amount=Decimal("999.00"),
            purchase_order_id="test-khalti-wrong-amount",
            gateway_payment_id="sandbox-pidx-wrong-amount",
        )
        lookup.return_value = {
            "pidx": "sandbox-pidx-wrong-amount",
            "total_amount": 249900,
            "status": "Completed",
            "transaction_id": "wrong-amount-transaction",
            "refunded": False,
        }

        self.client.get(reverse("payments:plan_payment_return"), {
            "pidx": "sandbox-pidx-wrong-amount",
            "purchase_order_id": payment.purchase_order_id,
            "status": "Completed",
        })

        payment.refresh_from_db()
        self.assertEqual(payment.status, PlanPayment.Status.INITIATED)
        self.assertFalse(
            OrganizationSubscription.objects.filter(
                organization=self.organization,
            ).exists()
        )

    @override_settings(
        ESEWA_SECRET_KEY="sandbox-secret",
        ESEWA_ENV="uat",
        ESEWA_PRODUCT_CODE="EPAYTEST",
    )
    def test_checkout_renders_signed_esewa_form_for_pending_payment(self):
        response = self.client.post(
            reverse("payments:start_plan_checkout", args=["PRO"]),
        )

        payment = PlanPayment.objects.get()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "https://rc-epay.esewa.com.np/api/epay/main/v2/form")
        self.assertContains(response, "Continue securely to eSewa")
        self.assertContains(response, "Order summary")
        self.assertContains(response, "Pro plan")
        self.assertContains(response, "NPR 999.00")
        self.assertEqual(payment.status, PlanPayment.Status.INITIATED)
        self.assertEqual(payment.amount, Decimal("999.00"))
        self.assertEqual(payment.gateway_payment_id, payment.purchase_order_id)
        fields = response.context["fields"]
        signed_values = (
            f"total_amount={fields['total_amount']},"
            f"transaction_uuid={payment.purchase_order_id},product_code=EPAYTEST"
        )
        expected_signature = base64.b64encode(
            hmac.new(b"sandbox-secret", signed_values.encode(), hashlib.sha256).digest()
        ).decode()
        self.assertEqual(fields["signature"], expected_signature)

    @override_settings(
        ESEWA_SECRET_KEY="sandbox-secret",
        ESEWA_ENV="uat",
        ESEWA_PRODUCT_CODE="EPAYTEST",
    )
    @patch("payments.views.plans.lookup_esewa_payment")
    def test_callback_activates_plan_only_after_signed_response_and_gateway_lookup(self, lookup):
        payment = PlanPayment.objects.create(
            organization=self.organization,
            initiated_by=self.manager,
            plan=PlanPayment.Plan.PRO,
            amount=Decimal("999.00"),
            purchase_order_id="test-order-1",
        )
        lookup.return_value = {
            "status": "COMPLETE",
            "total_amount": "999.00",
            "transaction_uuid": payment.purchase_order_id,
            "product_code": "EPAYTEST",
            "ref_id": "gateway-transaction-1",
        }
        self.client.logout()

        response = self.client.get(reverse("payments:plan_payment_return"), {
            "data": esewa_response_data(payment),
        })

        payment.refresh_from_db()
        subscription = OrganizationSubscription.objects.get(organization=self.organization)
        self.assertRedirects(response, "/settings/?tab=billing", fetch_redirect_response=False)
        self.assertEqual(payment.status, PlanPayment.Status.SUCCESS)
        self.assertEqual(payment.gateway_transaction_id, "gateway-transaction-1")
        self.assertEqual(subscription.plan, OrganizationSubscription.Plan.PRO)

    @override_settings(
        ESEWA_SECRET_KEY="sandbox-secret",
        ESEWA_ENV="uat",
        ESEWA_PRODUCT_CODE="EPAYTEST",
    )
    @patch("payments.views.plans.lookup_esewa_payment")
    def test_callback_amount_mismatch_does_not_activate_plan(self, lookup):
        payment = PlanPayment.objects.create(
            organization=self.organization,
            initiated_by=self.manager,
            plan=PlanPayment.Plan.BUSINESS,
            amount=Decimal("2499.00"),
            purchase_order_id="test-order-2",
        )
        lookup.return_value = {
            "status": "COMPLETE",
            "total_amount": "999.00",
            "transaction_uuid": payment.purchase_order_id,
            "product_code": "EPAYTEST",
            "ref_id": "wrong-amount-transaction",
        }

        self.client.get(reverse("payments:plan_payment_return"), {
            "data": esewa_response_data(payment, amount="999.00"),
        })

        payment.refresh_from_db()
        self.assertEqual(payment.status, PlanPayment.Status.INITIATED)
        lookup.assert_not_called()
        self.assertFalse(
            OrganizationSubscription.objects.filter(
                organization=self.organization,
                plan=OrganizationSubscription.Plan.BUSINESS,
            ).exists()
        )

    @override_settings(
        ESEWA_SECRET_KEY="sandbox-secret",
        ESEWA_ENV="uat",
        ESEWA_PRODUCT_CODE="EPAYTEST",
    )
    @patch("payments.views.plans.lookup_esewa_payment")
    def test_callback_with_invalid_signature_does_not_activate_plan(self, lookup):
        payment = PlanPayment.objects.create(
            organization=self.organization,
            initiated_by=self.manager,
            plan=PlanPayment.Plan.PRO,
            amount=Decimal("999.00"),
            purchase_order_id="test-order-3",
        )
        response_data = json.loads(
            base64.b64decode(esewa_response_data(payment))
        )
        response_data["total_amount"] = "2499.00"
        encoded_response = base64.b64encode(json.dumps(response_data).encode()).decode()

        self.client.get(reverse("payments:plan_payment_return"), {"data": encoded_response})

        payment.refresh_from_db()
        self.assertEqual(payment.status, PlanPayment.Status.INITIATED)
        lookup.assert_not_called()
