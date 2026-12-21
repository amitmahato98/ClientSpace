# ClientSpace

ClientSpace - Project and Client Management System

## Subscription plans and Khalti sandbox setup

Workspace subscriptions are managed from **Settings > Billing & Plan**. The Starter plan allows 3 clients, 1 team seat, and 5 payment requests per calendar month; Pro is NPR 999/month and Business is NPR 2,499/month. Pro and Business activate only after the server verifies the Khalti transaction with its lookup API. Subscriptions are currently 30 days and renew manually.

To test checkout without real money:

1. Register a sandbox merchant at [Khalti’s test portal](https://test-admin.khalti.com/#/join/merchant) and copy its `live_secret_key`.
2. Set `KHALTI_ENV=sandbox` and `KHALTI_SECRET_KEY=<your sandbox key>` in the local `.env` file. Never commit the key or paste it into chat.
3. Run `python manage.py migrate` to apply the subscription and gateway-provider migrations.
4. Set `SITE_URL=http://127.0.0.1:8000`, run `python manage.py runserver 127.0.0.1:8000`, and keep the server running until Khalti returns to the app.
5. Open **Settings > Billing & Plan** and choose a plan.
6. Use a sandbox Khalti ID (`9800000000`–`9800000005`), MPIN `1111`, and OTP `987654`, as listed in the [official Khalti ePayment docs](https://docs.khalti.com/khalti-epayment/).
7. This project is sandbox-only; live payments are disabled. Existing eSewa callbacks remain supported for previously initiated UAT payments.

Only the status returned by Khalti’s server-side lookup API as `Completed` activates a plan. Production checkout requires a separate implementation and merchant credentials.

# Team Members

1. Amit Mahato

2. Aashish Rai

3. Anmol Ojha

4. Sushant Pahari

5. Rajan Rai

6. Paru Hang Limbu

7. Pusparaj Katuwal

8. Amardip Sah