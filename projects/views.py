import logging
import secrets
import string

from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.mail import send_mail
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone as tz
from django.views.decorators.http import require_http_methods

from accounts.decorators import manager_required, staff_or_above
from accounts.models import Organization, OrganizationMembership
from accounts.views import get_user_organization
from .activity import (
    log_project_created,
    log_staff_assigned,
    log_staff_removed,
    log_task_added,
    log_task_updated,
    log_task_deleted,
    log_task_status,
)
from .forms import ProjectForm, ProjectStaffAssignForm, TaskForm, TaskStatusUpdateForm
from .models import Project, Task, ProjectActivity

User = get_user_model()
logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# Password generator
# ──────────────────────────────────────────────────────────────────────────────

def _generate_temp_password(length: int = 14) -> str:
    """
    Cryptographically secure random temporary password.

    Uses secrets.choice() (backed by os.urandom()).  Guarantees at least one
    character from each class so the password satisfies common policies.
    """
    lower   = string.ascii_lowercase
    upper   = string.ascii_uppercase
    digits  = string.digits
    special = "!@#$%^&*"
    alphabet = lower + upper + digits + special

    mandatory = [
        secrets.choice(lower),
        secrets.choice(upper),
        secrets.choice(digits),
        secrets.choice(special),
    ]
    rest = [secrets.choice(alphabet) for _ in range(length - len(mandatory))]
    combined = mandatory + rest
    secrets.SystemRandom().shuffle(combined)
    return "".join(combined)


# ──────────────────────────────────────────────────────────────────────────────
# Email helpers
# ──────────────────────────────────────────────────────────────────────────────

def _send_client_welcome_email(
    *,
    client_email: str,
    client_username: str,
    temp_password: str,
    project_name: str,
    organization_name: str,
    login_url: str,
) -> None:
    """
    Send the welcome / credentials email to a newly created Client.

    Only called via transaction.on_commit() so the email is never dispatched
    before the database row is safely committed.
    """
    from_addr = (
        django_settings.DEFAULT_FROM_EMAIL
        or django_settings.EMAIL_HOST_USER
    )

    subject = "Welcome to ClientSpace — Your Project Access"
    body = (
        f"Hello,\n\n"
        f"A ClientSpace account has been created for you by {organization_name}.\n\n"
        f"Your login credentials are:\n\n"
        f"    Username:           {client_username}\n"
        f"    Temporary password: {temp_password}\n\n"
        f"Project: {project_name}\n\n"
        f"Sign in here: {login_url}\n\n"
        f"After logging in you will be able to view your project information "
        f"and track project progress.\n\n"
        f"You do not need to create an organisation — your account has already "
        f"been associated with {organization_name} and your project.\n\n"
        f"For security, please change your password after your first login.\n\n"
        f"Regards,\n"
        f"ClientSpace Team\n"
    )

    send_mail(
        subject=subject,
        message=body,
        from_email=from_addr,
        recipient_list=[client_email],
        fail_silently=False,
    )


def _send_project_notification_email(
    *,
    client_email: str,
    client_username: str,
    project_name: str,
    organization_name: str,
    login_url: str,
) -> None:
    """
    Notify an *existing* client that a new project has been assigned to them.

    No credentials are included because the client already has an account.
    """
    from_addr = (
        django_settings.DEFAULT_FROM_EMAIL
        or django_settings.EMAIL_HOST_USER
    )

    subject = f"ClientSpace — New project assigned: {project_name}"
    body = (
        f"Hello {client_username},\n\n"
        f"A new project has been assigned to your ClientSpace account by "
        f"{organization_name}.\n\n"
        f"Project: {project_name}\n\n"
        f"Sign in to view your project: {login_url}\n\n"
        f"Regards,\n"
        f"ClientSpace Team\n"
    )

    send_mail(
        subject=subject,
        message=body,
        from_email=from_addr,
        recipient_list=[client_email],
        fail_silently=False,
    )


# ──────────────────────────────────────────────────────────────────────────────
# PROJECT LIST
# ──────────────────────────────────────────────────────────────────────────────

@login_required
def project_list(request):
    """
    Show projects appropriate to the logged-in user's role.

    MANAGER / STAFF  → all projects (scoped to their org where applicable)
    CLIENT           → only projects where project.client == request.user
    """
    if request.user.is_client:
        projects = (
            Project.objects
            .select_related("client", "created_by", "organization")
            .filter(client=request.user)
        )
    else:
        projects = (
            Project.objects
            .select_related("client", "created_by", "organization")
            .all()
        )

    return render(request, "projects/projects.html", {"projects": projects})


# ──────────────────────────────────────────────────────────────────────────────
# PROJECT CREATE  — MANAGER ONLY
# ──────────────────────────────────────────────────────────────────────────────

@manager_required
def project_create(request):
    """
    GET  → display the blank project creation form.
    POST → inside a single transaction.atomic():

    CREATE mode (new client username + email):
        1. Generate secure temp password
        2. Create accounts.User  (role=CLIENT, password hashed by create_user())
        3. Create OrganizationMembership  (client → manager's org, role=CLIENT)
        4. Create Project  (client=new user, organization=manager's org)
        5. on_commit: send welcome email with credentials

    REUSE mode (existing CLIENT username + email, same user):
        1. Resolve existing client user from form
        2. Ensure OrganizationMembership exists  (get_or_create — idempotent)
        3. Create Project  (client=existing user, organization=manager's org)
        4. on_commit: send new-project notification email (no credentials)

    In both modes:
        - created_by  = request.user          (server-side only)
        - organization = manager's org         (server-side only)
        - client       = resolved client user  (server-side only)
        None of these are read from POST data.

    The @manager_required decorator renders 403.html for STAFF and CLIENT
    so they can never reach this view even by direct URL entry.
    """
    # Resolve the manager's organisation up front so we can surface a clear
    # error immediately if the manager somehow has no org (shouldn't happen
    # in normal flow but defensive programming is worthwhile).
    from accounts.models import OrganizationMembership

    manager_org = get_user_organization(request.user)
    if manager_org is None:
        messages.error(
            request,
            "You must set up your organisation before creating projects. "
            "Please complete the onboarding step first.",
        )
        return redirect(reverse("accounts:create_organization"))

    from payments import plans

    if request.method == "POST":
        form = ProjectForm(request.POST)
        if form.is_valid():
            cd               = form.cleaned_data
            client_mode      = form.client_mode           # "create" | "reuse"
            existing_client  = form.existing_client_user  # User | None
            client_username  = cd["client_username"]
            client_email     = cd["client_email"]
            project_name     = cd["name"]
            org_name         = manager_org.name

            login_url = request.build_absolute_uri(reverse("accounts:login"))

            # Temp password only needed (and generated) for CREATE mode.
            temp_password = _generate_temp_password() if client_mode == "create" else None

            try:
                with transaction.atomic():
                    Organization.objects.select_for_update().get(pk=manager_org.pk)

                    # ── Resolve / create the client user ──────────────────
                    if client_mode == "create":
                        if plans.limit_reached(manager_org, "clients"):
                            raise plans.PlanLimitReached("clients")
                        client_user = User.objects.create_user(
                            username  = client_username,
                            email     = client_email,
                            password  = temp_password,       # hashed by create_user()
                            role      = User.Role.CLIENT,
                            is_active = True,
                        )
                        # temp_password lives only in local memory until the
                        # on_commit closure fires; it is never stored in the DB.
                    else:
                        # REUSE mode — existing CLIENT account
                        client_user = existing_client

                    # ── Ensure the client belongs to the manager's org ─────
                    # get_or_create is idempotent — safe to call even if the
                    # membership already exists from a previous project.
                    membership_exists = OrganizationMembership.objects.filter(
                        user=client_user,
                        organization=manager_org,
                    ).exists()
                    if not membership_exists:
                        if plans.limit_reached(manager_org, "clients"):
                            raise plans.PlanLimitReached("clients")
                    OrganizationMembership.objects.get_or_create(
                        user         = client_user,
                        organization = manager_org,
                        defaults     = {"role": OrganizationMembership.Role.CLIENT},
                    )

                    # ── Create the project ────────────────────────────────
                    project = form.save(commit=False)
                    project.client       = client_user    # server-side only
                    project.created_by   = request.user  # server-side only
                    project.organization = manager_org   # server-side only
                    project.save()

                    # Phase 4 — Activity: project created
                    log_project_created(actor=request.user, project=project)

                    # ── Phase 2 Payment: auto-create 20% initial request ──
                    # Only create a PaymentRequest when:
                    #   (a) the project has a positive budget, and
                    #   (b) the project has a client (always true here, but
                    #       defensive check avoids an IntegrityError).
                    # The amount is stored as Decimal to match the model field.
                    if project.budget and project.budget > 0 and project.client:
                        if plans.limit_reached(manager_org, "invoices"):
                            raise plans.PlanLimitReached("invoices")
                        from decimal import Decimal
                        from payments.models import PaymentRequest as _PaymentRequest
                        initial_amount = (project.budget * Decimal("0.20")).quantize(
                            Decimal("0.01")
                        )
                        _PaymentRequest.objects.create(
                            project    = project,
                            client     = project.client,
                            created_by = request.user,
                            title      = "Initial Payment (20%)",
                            description=(
                                f"Automatic 20% initial payment for project "
                                f'"{project.name}". '
                                f"Total budget: NPR {project.budget:,.2f}."
                            ),
                            amount = initial_amount,
                            status = _PaymentRequest.Status.PENDING,
                        )
                        logger.info(
                            "Auto-created 20%% PaymentRequest (NPR %s) for project #%d",
                            initial_amount, project.pk,
                        )

                    # ── Schedule the outbound email after commit ──────────
                    # Capture all values in the closure NOW, before the
                    # request object may be recycled.
                    if client_mode == "create":
                        def _send_email(
                            _email    = client_email,
                            _username = client_username,
                            _pwd      = temp_password,
                            _proj     = project_name,
                            _org      = org_name,
                            _url      = login_url,
                        ):
                            try:
                                _send_client_welcome_email(
                                    client_email      = _email,
                                    client_username   = _username,
                                    temp_password     = _pwd,
                                    project_name      = _proj,
                                    organization_name = _org,
                                    login_url         = _url,
                                )
                            except Exception as exc:
                                logger.error(
                                    "Failed to send welcome email to %s: %s",
                                    _email, exc,
                                )
                    else:
                        def _send_email(
                            _email    = client_email,
                            _username = client_username,
                            _proj     = project_name,
                            _org      = org_name,
                            _url      = login_url,
                        ):
                            try:
                                _send_project_notification_email(
                                    client_email      = _email,
                                    client_username   = _username,
                                    project_name      = _proj,
                                    organization_name = _org,
                                    login_url         = _url,
                                )
                            except Exception as exc:
                                logger.error(
                                    "Failed to send project notification to %s: %s",
                                    _email, exc,
                                )

                    transaction.on_commit(_send_email)

            except plans.PlanLimitReached as exc:
                return redirect(f"{reverse('payments:upgrade')}?feature={exc.quota}")
            except Exception as exc:
                logger.error("project_create failed: %s", exc)
                messages.error(
                    request,
                    "Something went wrong while creating the project. "
                    "Please try again.",
                )
                return render(request, "projects/project_form.html", {"form": form})

            if client_mode == "create":
                success_msg = (
                    f'Project "{project.name}" created successfully. '
                    f'A new client account has been created and login credentials '
                    f'have been emailed to {client_email}.'
                )
            else:
                success_msg = (
                    f'Project "{project.name}" created successfully. '
                    f'It has been assigned to the existing client '
                    f'"{client_username}".'
                )

            messages.success(request, success_msg)
            return redirect("projects:project_list")

    else:
        form = ProjectForm()

    return render(request, "projects/project_form.html", {"form": form})


# ──────────────────────────────────────────────────────────────────────────────
# PROJECT DETAIL
# ──────────────────────────────────────────────────────────────────────────────

@login_required
def project_detail(request, pk):
    """
    Display details for a single project loaded from the database.

    Authorization:
      MANAGER / STAFF  → can view any project
      CLIENT           → can only view projects where project.client == request.user
                         silently 404s on mismatch to avoid leaking existence

    Phase 5: Task filtering via GET parameters:
      ?status=PENDING|IN_PROGRESS|COMPLETED
      ?priority=LOW|MEDIUM|HIGH
      ?assigned_to=<user_id>

    Context extras:
      assigned_staff   — active StaffAssignment queryset (Phase 1)
      assign_form      — ProjectStaffAssignForm for the modal (MANAGER only)
      tasks            — Task queryset for this project (filtered if params present)
      filter_status    — current status filter value (for form persistence)
      filter_priority  — current priority filter value
      filter_assigned  — current assigned user ID filter value
    """
    from staff.models import StaffAssignment

    qs = Project.objects.select_related("client", "created_by", "organization")

    if request.user.is_client:
        project = get_object_or_404(qs, pk=pk, client=request.user)
        session_key = f"portal_viewed_{project.pk}"
        if not request.session.get(session_key):
            request.session[session_key] = True
            try:
                from notifications.service import notify_client_portal_viewed
                recipient = project.created_by
                if recipient:
                    notify_client_portal_viewed(
                        recipient=recipient,
                        client=request.user,
                        project=project,
                    )
            except Exception:
                pass
    else:
        project = get_object_or_404(qs, pk=pk)


    # Assigned staff — always load so STAFF/CLIENT can see the list (read-only)
    assigned_staff = (
        StaffAssignment.objects
        .filter(project=project, is_active=True)
        .select_related("staff", "staff__user")
        .order_by("assigned_at")
    )

    # Tasks for this project — start with base queryset
    tasks = (
        Task.objects
        .filter(project=project)
        .select_related("assigned_to", "created_by")
    )

    # Phase 5: Apply filters from GET parameters
    filter_status = request.GET.get("status", "")
    filter_priority = request.GET.get("priority", "")
    filter_assigned = request.GET.get("assigned_to", "")

    if filter_status:
        tasks = tasks.filter(status=filter_status)
    if filter_priority:
        tasks = tasks.filter(priority=filter_priority)
    if filter_assigned:
        tasks = tasks.filter(assigned_to_id=filter_assigned)

    tasks = tasks.order_by("due_date", "-priority", "title")

    # Assign form — only built for managers (avoids unnecessary query for others)
    assign_form = None
    if request.user.is_manager and project.organization:
        assign_form = ProjectStaffAssignForm(
            project=project,
            organization=project.organization,
        )

    # Activity log — visible to MANAGER and STAFF only; hidden from CLIENT
    activities = None
    if not request.user.is_client:
        activities = (
            ProjectActivity.objects
            .filter(project=project)
            .select_related("actor")
            .order_by("-created_at")[:50]   # latest 50 entries
        )

    # Payment requests for the Payments tab — MANAGER/STAFF only.
    # Clients do not see this tab; they use /payments/my/ instead.
    payment_requests = None
    if not request.user.is_client:
        from payments.models import PaymentRequest
        payment_requests = (
            PaymentRequest.objects
            .filter(project=project)
            .order_by("created_at")
        )

    return render(request, "projects/projectdetails.html", {
        "project": project,
        "assigned_staff": assigned_staff,
        "assign_form": assign_form,
        "tasks": tasks,
        "activities": activities,
        "payment_requests": payment_requests,
        "filter_status": filter_status,
        "filter_priority": filter_priority,
        "filter_assigned": filter_assigned,
    })


# ──────────────────────────────────────────────────────────────────────────────
# ASSIGN STAFF  — MANAGER ONLY
# ──────────────────────────────────────────────────────────────────────────────

@manager_required
def assign_staff(request, pk):
    """
    POST-only endpoint.  Assigns one or more eligible Staff members to the
    given project by creating StaffAssignment records.

    Authorization chain (all enforced server-side):
      1. @manager_required  →  must be authenticated + MANAGER role
      2. Project must exist
      3. Project must belong to the manager's organisation
      4. Every submitted staff ID is validated against the eligible queryset
         (same org, has account, not already assigned) by ProjectStaffAssignForm

    Duplicate-safe: because we exclude already-active assignments from the
    eligible queryset, a staff member who is already assigned cannot be
    selected — the form will reject the submission if someone forges the POST.
    """
    from staff.models import StaffAssignment

    if request.method != "POST":
        return redirect("projects:project_detail", pk=pk)

    # ── Resolve manager's organisation ───────────────────────────────────────
    manager_org = get_user_organization(request.user)
    if manager_org is None:
        messages.error(request, "You must belong to an organisation to assign staff.")
        return redirect("projects:project_detail", pk=pk)

    # ── Load & authorise project ──────────────────────────────────────────────
    project = get_object_or_404(
        Project,
        pk=pk,
        organization=manager_org,   # cross-org attack prevention
    )

    # ── Validate submitted staff IDs ─────────────────────────────────────────
    form = ProjectStaffAssignForm(
        request.POST,
        project=project,
        organization=manager_org,
    )

    if not form.is_valid():
        # Collect the first meaningful error to surface via messages
        error_text = " ".join(
            str(e)
            for field_errors in form.errors.values()
            for e in field_errors
        )
        messages.error(request, error_text or "Invalid staff selection.")
        return redirect("projects:project_detail", pk=pk)

    eligible_staff = form.cleaned_data["staff_ids"]   # validated Staff QS items

    newly_assigned = []
    for staff_member in eligible_staff:
        # Final duplicate guard: skip if an active assignment already exists.
        # This handles the race where two requests land simultaneously.
        _, created = StaffAssignment.objects.get_or_create(
            staff=staff_member,
            project=project,
            is_active=True,
            defaults={
                "work": "Assigned to project",
                "assigned_by": request.user,
            },
        )
        if created:
            newly_assigned.append(staff_member)
            # Phase 3 — Event A: notify the staff member
            if staff_member.user:
                from notifications.service import notify_staff_assigned_to_project
                notify_staff_assigned_to_project(
                    actor=request.user,
                    staff_user=staff_member.user,
                    project=project,
                )
            # Phase 4 — Activity: staff assigned
            staff_full = f"{staff_member.first_name} {staff_member.last_name}".strip()
            log_staff_assigned(
                actor=request.user,
                project=project,
                staff_name=staff_full,
            )

    if newly_assigned:
        if len(newly_assigned) == 1:
            name = f"{newly_assigned[0].first_name} {newly_assigned[0].last_name}".strip()
            messages.success(request, f"{name} was assigned to this project.")
        else:
            names = ", ".join(
                f"{s.first_name} {s.last_name}".strip() for s in newly_assigned
            )
            messages.success(request, f"{len(newly_assigned)} staff members assigned: {names}.")
    else:
        messages.info(request, "No new staff were assigned (already assigned or none selected).")

    return redirect("projects:project_detail", pk=pk)


# ──────────────────────────────────────────────────────────────────────────────
# REMOVE STAFF  — MANAGER ONLY
# ──────────────────────────────────────────────────────────────────────────────

@manager_required
def remove_staff(request, pk, assignment_id):
    """
    POST-only endpoint.  Removes a Staff member from a project by marking
    the StaffAssignment as inactive.

    This does NOT delete the User, deactivate the Staff account, delete
    the Project, or remove the staff member's organisation membership.
    It only marks the Project ↔ Staff relationship as inactive.

    Authorization chain:
      1. @manager_required
      2. Project must belong to the manager's organisation
      3. StaffAssignment must belong to that project
    """
    from staff.models import StaffAssignment

    if request.method != "POST":
        return redirect("projects:project_detail", pk=pk)

    manager_org = get_user_organization(request.user)
    if manager_org is None:
        messages.error(request, "You must belong to an organisation to manage staff.")
        return redirect("projects:project_detail", pk=pk)

    project = get_object_or_404(
        Project,
        pk=pk,
        organization=manager_org,
    )

    assignment = get_object_or_404(
        StaffAssignment,
        pk=assignment_id,
        project=project,        # must belong to this project
        is_active=True,
    )

    staff_name = f"{assignment.staff.first_name} {assignment.staff.last_name}".strip()

    assignment.is_active = False
    assignment.completed_at = tz.now()
    assignment.save(update_fields=["is_active", "completed_at"])

    # Phase 4 — Activity: staff removed
    log_staff_removed(actor=request.user, project=project, staff_name=staff_name)

    messages.success(request, f"{staff_name} has been removed from this project.")
    return redirect("projects:project_detail", pk=pk)


# ──────────────────────────────────────────────────────────────────────────────
# TASK CREATE  — MANAGER ONLY
# ──────────────────────────────────────────────────────────────────────────────

@manager_required
def task_create(request, pk):
    """
    Create a new Task for the given project.

    Authorization chain:
      1. @manager_required  — MANAGER role + authenticated
      2. project.organization == manager's org  — cross-org prevention
      3. TaskForm.clean_assigned_to()  — assigned user must have active
         Phase 1 StaffAssignment to this project

    GET  → blank TaskForm
    POST → validate + save, redirect to project detail
    """
    manager_org = get_user_organization(request.user)
    if manager_org is None:
        messages.error(request, "You must belong to an organisation to create tasks.")
        return redirect("projects:project_detail", pk=pk)

    project = get_object_or_404(Project, pk=pk, organization=manager_org)

    if request.method == "POST":
        form = TaskForm(request.POST, project=project)
        if form.is_valid():
            task = form.save(commit=False)
            task.project    = project         # server-side only
            task.created_by = request.user    # server-side only
            task.save()

            # Phase 3 — Event B: notify the assigned staff member
            if task.assigned_to:
                from notifications.service import notify_task_assigned
                notify_task_assigned(actor=request.user, task=task)

            # Phase 4 — Activity: task created
            log_task_added(actor=request.user, project=project, task=task)

            assignee = task.assigned_display_name
            messages.success(
                request,
                f'Task "{task.title}" created and assigned to {assignee}.'
            )
            return redirect("projects:project_detail", pk=pk)
    else:
        form = TaskForm(project=project)

    return render(request, "projects/task_form.html", {
        "form": form,
        "project": project,
        "form_title": "Create Task",
        "submit_label": "Create Task",
    })


# ──────────────────────────────────────────────────────────────────────────────
# TASK EDIT  — MANAGER ONLY
# ──────────────────────────────────────────────────────────────────────────────

@manager_required
def task_edit(request, pk, task_id):
    """
    Edit an existing Task.

    Authorization chain:
      1. @manager_required
      2. project.organization == manager's org
      3. task.project == project  (prevents cross-project task manipulation)
      4. TaskForm.clean_assigned_to()  — reassigned user must still have
         active Phase 1 assignment to this project

    GET  → TaskForm pre-filled with task data
    POST → validate + save, redirect to project detail
    """
    manager_org = get_user_organization(request.user)
    if manager_org is None:
        messages.error(request, "You must belong to an organisation to edit tasks.")
        return redirect("projects:project_detail", pk=pk)

    project = get_object_or_404(Project, pk=pk, organization=manager_org)
    task    = get_object_or_404(Task, pk=task_id, project=project)

    if request.method == "POST":
        form = TaskForm(request.POST, project=project, instance=task)
        if form.is_valid():
            previous_assignee = task.assigned_to  # capture before save
            form.save()

            # Phase 3 — Event B (reassign): notify if assigned_to changed
            if task.assigned_to and task.assigned_to != previous_assignee:
                from notifications.service import notify_task_reassigned
                notify_task_reassigned(
                    actor=request.user,
                    task=task,
                    previous_user=previous_assignee,
                )

            # Phase 4 — Activity: task updated
            log_task_updated(actor=request.user, project=project, task=task)

            messages.success(request, f'Task "{task.title}" updated successfully.')
            return redirect("projects:project_detail", pk=pk)
    else:
        form = TaskForm(project=project, instance=task)

    return render(request, "projects/task_form.html", {
        "form": form,
        "project": project,
        "task": task,
        "form_title": "Edit Task",
        "submit_label": "Save Changes",
    })


# ──────────────────────────────────────────────────────────────────────────────
# TASK DELETE  — MANAGER ONLY
# ──────────────────────────────────────────────────────────────────────────────

@manager_required
def task_delete(request, pk, task_id):
    """
    Delete a Task.  POST only.

    Authorization chain:
      1. @manager_required
      2. project.organization == manager's org
      3. task.project == project
    """
    if request.method != "POST":
        return redirect("projects:project_detail", pk=pk)

    manager_org = get_user_organization(request.user)
    if manager_org is None:
        messages.error(request, "You must belong to an organisation to delete tasks.")
        return redirect("projects:project_detail", pk=pk)

    project = get_object_or_404(Project, pk=pk, organization=manager_org)
    task    = get_object_or_404(Task, pk=task_id, project=project)

    title = task.title
    task.delete()

    # Phase 4 — Activity: task deleted
    log_task_deleted(actor=request.user, project=project, task_title=title)

    messages.success(request, f'Task "{title}" has been deleted.')
    return redirect("projects:project_detail", pk=pk)


@login_required
@manager_required
def task_overview(request):
    manager_org = get_user_organization(request.user)
    if manager_org is None:
        messages.error(request, "You must belong to an organisation to view tasks.")
        return redirect("projects:project_list")

    tasks = (
        Task.objects
        .filter(project__organization=manager_org)
        .select_related("project", "assigned_to")
        .order_by("assigned_to__username", "due_date", "-priority")
    )

    # `completion_percent` is now a real, staff-editable field (set via the
    # slider on "My Tasks") rather than a value derived from `status`, so
    # the manager view below reads it straight off each task.
    tasks_by_staff = {}
    for task in tasks:
        tasks_by_staff.setdefault(task.assigned_to, []).append(task)

    return render(request, "projects/task_overview.html", {
        "tasks": tasks,
        "tasks_by_staff": tasks_by_staff,
    })

# ──────────────────────────────────────────────────────────────────────────────
# MY TASKS  — STAFF ONLY
# ──────────────────────────────────────────────────────────────────────────────

@staff_or_above
def my_tasks(request):
    """
    List all tasks assigned to the currently logged-in user.

    Access rules:
      • MANAGER → redirected to project list (they manage via project pages)
      • STAFF   → sees only tasks where task.assigned_to == request.user
      • CLIENT  → blocked by @staff_or_above (403)

    A Staff member cannot see tasks belonging to other Staff members —
    the queryset is hard-filtered to request.user.
    """
    if request.user.is_manager:
        return redirect("projects:project_list")

    tasks = (
        Task.objects
        .filter(assigned_to=request.user)
        .select_related("project", "project__organization", "created_by")
        .order_by("due_date", "-priority", "title")
    )

    # Group by status for a cleaner UI
    pending_tasks     = tasks.filter(status=Task.Status.PENDING)
    inprogress_tasks  = tasks.filter(status=Task.Status.IN_PROGRESS)
    completed_tasks   = tasks.filter(status=Task.Status.COMPLETED)

    return render(request, "projects/my_tasks.html", {
        "tasks":            tasks,
        "pending_tasks":    pending_tasks,
        "inprogress_tasks": inprogress_tasks,
        "completed_tasks":  completed_tasks,
    })


# ──────────────────────────────────────────────────────────────────────────────
# TASK STATUS UPDATE  — STAFF ONLY (own tasks)
# ──────────────────────────────────────────────────────────────────────────────

@staff_or_above
def task_status_update(request, task_id):
    """
    Allow a Staff member to update the status of their own assigned task.

    Security:
      • @staff_or_above  — authenticated STAFF or MANAGER
      • task.assigned_to == request.user  — ownership check (STAFF only)
        Managers can update status via task_edit instead.
      • TaskStatusUpdateForm  — exposes ONLY the status field; project,
        assigned_to, and all other fields are never accepted from POST.

    POST only.
    """
    if request.method != "POST":
        return redirect("projects:my_tasks")

    # Only STAFF may use this endpoint; redirect managers to project page
    if request.user.is_manager:
        return redirect("projects:project_list")

    # Ownership check — staff can only update their own tasks
    task = get_object_or_404(Task, pk=task_id, assigned_to=request.user)

    form = TaskStatusUpdateForm(request.POST)
    if form.is_valid():
        new_status = form.cleaned_data["status"]
        task.status = new_status
        task.save(update_fields=["status", "updated_at"])

        # Phase 3 — Event C: notify manager(s) of the status change
        from notifications.service import notify_task_status_updated
        notify_task_status_updated(actor=request.user, task=task)

        # Phase 4 — Activity: task status changed
        log_task_status(actor=request.user, project=task.project, task=task)

        messages.success(
            request,
            f'Task "{task.title}" marked as {task.get_status_display()}.'
        )
    else:
        messages.error(request, "Invalid status value.")

    return redirect("projects:my_tasks")


# ──────────────────────────────────────────────────────────────────────────────
# AJAX TASK STATUS UPDATE  — Phase 5
# ──────────────────────────────────────────────────────────────────────────────

@staff_or_above
@require_http_methods(["POST"])
def task_status_update_ajax(request, task_id):
    """
    AJAX endpoint: Allow a Staff member to update the status of their own assigned task.

    Returns JSON: {"success": true, "message": "...", "new_status": "...", "new_status_display": "..."}

    Security:
      • @staff_or_above  — authenticated STAFF or MANAGER
      • task.assigned_to == request.user  — ownership check (STAFF only)
        Managers are redirected to use task_edit instead.
      • Triggers Phase 3 notifications and Phase 4 activity log exactly as before.

    POST body: {"status": "PENDING"|"IN_PROGRESS"|"COMPLETED"}
    """
    # Only STAFF may use this endpoint; redirect managers
    if request.user.is_manager:
        return JsonResponse({
            "success": False,
            "error": "Managers should use the task edit page.",
        }, status=403)

    # Ownership check — staff can only update their own tasks
    task = get_object_or_404(Task, pk=task_id, assigned_to=request.user)

    # Parse JSON body
    import json
    try:
        data = json.loads(request.body)
        new_status = data.get("status", "").upper()
    except (json.JSONDecodeError, AttributeError):
        return JsonResponse({
            "success": False,
            "error": "Invalid JSON body.",
        }, status=400)

    # Validate status choice
    valid_statuses = [choice[0] for choice in Task.Status.choices]
    if new_status not in valid_statuses:
        return JsonResponse({
            "success": False,
            "error": f"Invalid status. Must be one of: {', '.join(valid_statuses)}",
        }, status=400)

    # Update task
    old_status = task.status
    task.status = new_status
    task.save(update_fields=["status", "updated_at"])

    # Phase 3 — Event C: notify manager(s) of the status change
    from notifications.service import notify_task_status_updated
    notify_task_status_updated(actor=request.user, task=task)

    # Phase 4 — Activity: task status changed
    log_task_status(actor=request.user, project=task.project, task=task)

    return JsonResponse({
        "success": True,
        "message": f'Task "{task.title}" marked as {task.get_status_display()}.',
        "new_status": task.status,
        "new_status_display": task.get_status_display(),
        "old_status": old_status,
    })


# ──────────────────────────────────────────────────────────────────────────────
# AJAX TASK COMPLETION % UPDATE  — STAFF ONLY (own tasks)
# ──────────────────────────────────────────────────────────────────────────────

@staff_or_above
@require_http_methods(["POST"])
def task_completion_update_ajax(request, task_id):
    """
    AJAX endpoint: allow a Staff member to set the completion percentage
    (0-100) of their own assigned task via the slider on "My Tasks".

    This is independent of `status` — the dropdown (Pending / In Progress /
    Completed) is untouched by this endpoint. The value set here is
    immediately visible to Managers on the Tasks overview page, since that
    page reads `task.completion_percent` directly.

    Returns JSON: {"success": true, "completion_percent": <int>, "message": "..."}

    Security:
      • @staff_or_above  — authenticated STAFF or MANAGER
      • task.assigned_to == request.user  — ownership check (STAFF only)
        Managers cannot use this endpoint; there is no manager-side editor
        for this field by design (it is a staff self-report).

    POST body: {"completion_percent": <int 0-100>}
    """
    # Only STAFF may use this endpoint.
    if request.user.is_manager:
        return JsonResponse({
            "success": False,
            "error": "Managers cannot edit a staff member's completion percentage.",
        }, status=403)

    # Ownership check — staff can only update their own tasks.
    task = get_object_or_404(Task, pk=task_id, assigned_to=request.user)

    import json
    try:
        data = json.loads(request.body)
        raw_value = data.get("completion_percent")
        new_value = int(raw_value)
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
        return JsonResponse({
            "success": False,
            "error": "completion_percent must be an integer between 0 and 100.",
        }, status=400)

    if new_value < 0 or new_value > 100:
        return JsonResponse({
            "success": False,
            "error": "completion_percent must be between 0 and 100.",
        }, status=400)

    task.completion_percent = new_value
    task.save(update_fields=["completion_percent", "updated_at"])

    return JsonResponse({
        "success": True,
        "message": f'Completion for "{task.title}" set to {new_value}%.',
        "completion_percent": task.completion_percent,
    })
