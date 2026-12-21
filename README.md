# ClientSpace

### A shared workspace for clients, projects, and teams.

ClientSpace helps organizations bring client relationships, project work, team access, and subscription billing together in one place. Managers, staff, and clients get role-appropriate access to the workspaces and projects they belong to.

**Organization workspaces · Project tracking · Team collaboration · Subscription plans**

---

## What you can do

- **Organize work by workspace** — manage an organization profile, membership, and branding.
- **Keep client work together** — connect clients to their organization and relevant projects.
- **Track projects** — create projects, assign team members, and follow progress and activity.
- **Collaborate with the right people** — give managers, staff, and clients access based on their organization membership.
- **Manage plans and payment requests** — view plan limits and subscription status from **Settings → Billing & Plan**.
- **Stay informed** — use notifications and the help center to find updates and guidance.

## Roles

| Role | Typical access |
| --- | --- |
| **Manager** | Manage the organization, projects, clients, team, and billing. |
| **Staff** | Work on assigned projects and organization tasks. |
| **Client** | View relevant projects and client-facing information. |

Organization membership determines access to organization-scoped resources. Django administrator access is managed separately.

## Plans

| Plan | Price | Clients | Team seats | Payment requests |
| --- | ---: | ---: | ---: | ---: |
| **Starter** | Free | 3 | 1 | 5/month |
| **Pro** | NPR 999/month | Unlimited | Up to 5 | Unlimited |
| **Business** | NPR 2,499/month | Unlimited | Up to 20 | Unlimited |

Pro includes custom organization branding and priority support. Business includes a white-label client portal and dedicated support. Plan limits and feature access are enforced by the application.

## Get started

### Requirements

- Python 3
- Git
- pip

### Install and run

```bash
git clone https://github.com/amitmahato98/ClientSpace.git
cd ClientSpace
python -m venv .venv
```

Activate the virtual environment:

```powershell
# Windows PowerShell
.venv\Scripts\Activate.ps1
```

```bash
# macOS / Linux
source .venv/bin/activate
```

Install dependencies, create your local environment file, and initialize the database:

```bash
python -m pip install -r requirements.txt
```

```powershell
# Windows PowerShell
Copy-Item .env.example .env
```

```bash
# macOS / Linux
cp .env.example .env
```

Edit `.env` and set a unique `SECRET_KEY`. Add email or payment credentials only if you plan to use those integrations. Then run:

```bash
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Open [http://127.0.0.1:8000/](http://127.0.0.1:8000/).

## Payment integrations

> [!IMPORTANT]
> Payment checkout is for **Khalti sandbox** and **eSewa UAT** only. Live payment processing is not enabled. Never put real or sandbox credentials in source control.

To try Khalti checkout:

1. Register a sandbox merchant in the [Khalti Test Portal](https://test-admin.khalti.com/#/join/merchant) and obtain its sandbox merchant key.
2. Set `KHALTI_ENV=sandbox`, `KHALTI_SECRET_KEY` to your sandbox key, and `SITE_URL=http://127.0.0.1:8000` in `.env`.
3. Start the server and open **Settings → Billing & Plan**.
4. Choose a paid plan and complete the sandbox checkout. Khalti test credentials are listed in the [official ePayment documentation](https://docs.khalti.com/khalti-epayment/).

ClientSpace verifies the transaction with Khalti's server-side lookup API before activating a plan; only a `Completed` transaction is accepted. Subscriptions last 30 days and renewals are manual. eSewa UAT support is also configured for testing and does not collect real payments.

See `.env.example` for the available settings. Keep your local `.env` file private.

## Development

Run the Django checks and test suite:

```bash
python manage.py check
python manage.py test
```

Check that model changes have migrations:

```bash
python manage.py makemigrations --check --dry-run
```

## Built with

- **Backend:** Python, Django
- **Frontend:** Django Templates, HTML, CSS, JavaScript, Tailwind CSS
- **Database:** SQLite
- **Payments:** Khalti sandbox and eSewa UAT

## Project team

Amit Mahato · Aashish Rai · Anmol Ojha · Sushant Pahari · Rajan Rai · Paru Hang Limbu · Pusparaj Katuwal · Amardip Sah

## Future directions

Production payment processing, automated renewals, richer project analytics, improved communication workflows, and additional organization customization are possible areas for future development.

---

**ClientSpace — bringing clients, teams, projects, and business workflows together.**
