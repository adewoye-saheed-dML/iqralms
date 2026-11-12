"""Central service layer for notification creation, idempotency, delivery dispatch, and domain events."""

import logging
from typing import List, Optional

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone as dj_timezone

from organizations.models import MembershipStatus, OrganizationMembership, active_membership

from .adapters import BaseNotificationProvider, DeliveryResult, get_provider_for_channel
from .models import (
    DeliveryChannel,
    DeliveryStatus,
    EventType,
    Notification,
    NotificationDelivery,
)

logger = logging.getLogger(__name__)


class RecipientNotActiveInOrganization(ValidationError):
    """Raised when attempting to notify a user who lacks active membership in the academy."""
    pass


def deliver_notification(
    notification: Notification,
    channel: DeliveryChannel,
    provider: Optional[BaseNotificationProvider] = None,
) -> NotificationDelivery:
    """Execute a delivery attempt for a notification through a provider adapter.

    Invariants:
    - Provider failures are recorded on the delivery record.
    - Provider failures NEVER delete or mutate the notification.
    - Provider failures NEVER raise an exception to the caller.
    """
    if provider is None:
        try:
            provider = get_provider_for_channel(channel)
        except ValueError as exc:
            # Unsupported or unconfigured channel
            delivery = NotificationDelivery.objects.create(
                notification=notification,
                channel=channel,
                provider="unknown",
                status=DeliveryStatus.FAILED,
                attempt_count=1,
                error_code="UNSUPPORTED_CHANNEL",
                error_message=str(exc),
                attempted_at=dj_timezone.now(),
            )
            return delivery

    delivery = NotificationDelivery(
        notification=notification,
        channel=channel,
        provider=provider.provider_name,
        status=DeliveryStatus.PENDING,
        attempt_count=0,
    )
    delivery.save()

    attempt_time = dj_timezone.now()
    delivery.attempt_count += 1
    delivery.attempted_at = attempt_time

    try:
        result: DeliveryResult = provider.send(notification, delivery)
        if result.success:
            delivery.status = DeliveryStatus.SENT
            delivery.provider_message_id = result.provider_message_id
            delivery.delivered_at = dj_timezone.now()
            delivery.error_code = ""
            delivery.error_message = ""
        else:
            delivery.status = DeliveryStatus.FAILED
            delivery.error_code = result.error_code
            delivery.error_message = result.error_message
    except Exception as exc:
        logger.exception("Unexpected exception in provider adapter %s: %s", provider.provider_name, exc)
        delivery.status = DeliveryStatus.FAILED
        delivery.error_code = "PROVIDER_EXCEPTION"
        delivery.error_message = "Delivery provider encountered an internal error."

    delivery.save(
        update_fields=[
            "status",
            "attempt_count",
            "attempted_at",
            "delivered_at",
            "provider_message_id",
            "error_code",
            "error_message",
        ]
    )
    return delivery


def create_notification(
    *,
    organization,
    event_type: EventType,
    recipient,
    title: str,
    summary: str = "",
    payload: Optional[dict] = None,
    idempotency_key: Optional[str] = None,
    channels: Optional[List[DeliveryChannel]] = None,
) -> Notification:
    """Create an academy-scoped notification with deterministic idempotency.

    Returns the created or existing Notification instance. The attribute
    ``_was_created`` is True if newly created, False if returned via idempotency.
    """
    if organization is None:
        raise ValidationError({"organization": "Organization is required."})

    # Validate recipient active membership
    membership = active_membership(user=recipient, organization=organization)
    if membership is None:
        raise RecipientNotActiveInOrganization(
            f"User '{recipient}' is not an active member of organization '{organization}'."
        )

    # Check idempotency key if provided
    if idempotency_key:
        existing = Notification.objects.filter(
            organization=organization, idempotency_key=idempotency_key
        ).first()
        if existing is not None:
            existing._was_created = False
            return existing

    clean_payload = dict(payload) if payload else {}

    try:
        with transaction.atomic():
            notification = Notification(
                organization=organization,
                event_type=event_type,
                recipient=recipient,
                title=title.strip(),
                summary=summary.strip(),
                payload=clean_payload,
                idempotency_key=idempotency_key,
            )
            notification.full_clean()
            notification.save()
            notification._was_created = True
    except IntegrityError:
        if idempotency_key:
            existing = Notification.objects.filter(
                organization=organization, idempotency_key=idempotency_key
            ).first()
            if existing is not None:
                existing._was_created = False
                return existing
        raise

    # Dispatch delivery attempts if requested
    if channels:
        for channel in channels:
            deliver_notification(notification=notification, channel=channel)

    return notification


# --- Domain Event Integrations (Tasks 8.1, 8.3, 8.6) -------------------------


def notify_booking_confirmed(
    booking,
    *,
    channels: Optional[List[DeliveryChannel]] = None,
) -> List[Notification]:
    """Emit BOOKING_CONFIRMED notifications for student, teacher, and authorized parent.

    Includes join link because recipient is authorized for this session.
    """
    org = booking.organization
    if not org:
        return []

    notifications = []
    student = booking.student
    teacher = booking.teacher

    base_payload = {
        "booking_id": booking.id,
        "student_id": student.id,
        "student_name": student.get_full_name() or student.username,
        "teacher_id": teacher.id,
        "teacher_name": teacher.get_full_name() or teacher.username,
        "track_name": booking.level.track.name,
        "level_name": booking.level.name,
        "start_time_utc": booking.start_time_utc.isoformat() if booking.start_time_utc else None,
        "duration_minutes": booking.duration_minutes,
        "video_join_url": booking.video_join_url,
    }

    # 1. Student notification
    if active_membership(user=student, organization=org):
        notif = create_notification(
            organization=org,
            event_type=EventType.BOOKING_CONFIRMED,
            recipient=student,
            title=f"Session Confirmed: {booking.level.track.name}",
            summary=(
                f"Your session with {base_payload['teacher_name']} is scheduled for "
                f"{booking.start_time_utc:%Y-%m-%d %H:%M} UTC."
            ),
            payload=base_payload,
            idempotency_key=f"booking:{booking.id}:confirmed:{student.id}",
            channels=channels,
        )
        notifications.append(notif)

    # 2. Linked active parents
    parent_links = (
        student.parent_links.select_related("parent").all()
        if hasattr(student, "parent_links")
        else []
    )
    for link in parent_links:
        parent = link.parent
        if active_membership(user=parent, organization=org):
            notif = create_notification(
                organization=org,
                event_type=EventType.BOOKING_CONFIRMED,
                recipient=parent,
                title=f"Session Confirmed: {base_payload['student_name']}",
                summary=(
                    f"Session for {base_payload['student_name']} with {base_payload['teacher_name']} "
                    f"is scheduled for {booking.start_time_utc:%Y-%m-%d %H:%M} UTC."
                ),
                payload=base_payload,
                idempotency_key=f"booking:{booking.id}:confirmed:{parent.id}",
                channels=channels,
            )
            notifications.append(notif)

    # 3. Teacher notification
    if active_membership(user=teacher, organization=org):
        notif = create_notification(
            organization=org,
            event_type=EventType.BOOKING_CONFIRMED,
            recipient=teacher,
            title=f"New Session: {base_payload['student_name']}",
            summary=(
                f"You have a session with {base_payload['student_name']} ({base_payload['track_name']}) "
                f"at {booking.start_time_utc:%Y-%m-%d %H:%M} UTC."
            ),
            payload=base_payload,
            idempotency_key=f"booking:{booking.id}:confirmed:{teacher.id}",
            channels=channels,
        )
        notifications.append(notif)

    return notifications


def notify_booking_cancelled(
    booking,
    *,
    channels: Optional[List[DeliveryChannel]] = None,
) -> List[Notification]:
    """Emit BOOKING_CANCELLED notifications. Join link is strictly omitted."""
    org = booking.organization
    if not org:
        return []

    notifications = []
    student = booking.student
    teacher = booking.teacher

    cancel_payload = {
        "booking_id": booking.id,
        "student_id": student.id,
        "student_name": student.get_full_name() or student.username,
        "teacher_id": teacher.id,
        "teacher_name": teacher.get_full_name() or teacher.username,
        "start_time_utc": booking.start_time_utc.isoformat() if booking.start_time_utc else None,
        "cancelled_at": dj_timezone.now().isoformat(),
    }

    # 1. Student
    if active_membership(user=student, organization=org):
        notif = create_notification(
            organization=org,
            event_type=EventType.BOOKING_CANCELLED,
            recipient=student,
            title=f"Session Cancelled: {booking.level.track.name}",
            summary=(
                f"Your session with {cancel_payload['teacher_name']} scheduled for "
                f"{booking.start_time_utc:%Y-%m-%d %H:%M} UTC has been cancelled."
            ),
            payload=cancel_payload,
            idempotency_key=f"booking:{booking.id}:cancelled:{student.id}",
            channels=channels,
        )
        notifications.append(notif)

    # 2. Linked parents
    for link in getattr(student, "parent_links", []).all() if hasattr(student, "parent_links") else []:
        parent = link.parent
        if active_membership(user=parent, organization=org):
            notif = create_notification(
                organization=org,
                event_type=EventType.BOOKING_CANCELLED,
                recipient=parent,
                title=f"Session Cancelled: {cancel_payload['student_name']}",
                summary=(
                    f"The session for {cancel_payload['student_name']} on "
                    f"{booking.start_time_utc:%Y-%m-%d %H:%M} UTC has been cancelled."
                ),
                payload=cancel_payload,
                idempotency_key=f"booking:{booking.id}:cancelled:{parent.id}",
                channels=channels,
            )
            notifications.append(notif)

    # 3. Teacher
    if active_membership(user=teacher, organization=org):
        notif = create_notification(
            organization=org,
            event_type=EventType.BOOKING_CANCELLED,
            recipient=teacher,
            title=f"Session Cancelled: {cancel_payload['student_name']}",
            summary=(
                f"Your session with {cancel_payload['student_name']} on "
                f"{booking.start_time_utc:%Y-%m-%d %H:%M} UTC was cancelled."
            ),
            payload=cancel_payload,
            idempotency_key=f"booking:{booking.id}:cancelled:{teacher.id}",
            channels=channels,
        )
        notifications.append(notif)

    return notifications


def notify_placement_reviewed(
    placement,
    *,
    channels: Optional[List[DeliveryChannel]] = None,
) -> List[Notification]:
    """Emit PLACEMENT_REVIEWED notification when a placement is finalized.

    Excludes audio recordings, teacher private review notes, or QC fields.
    """
    org = placement.organization
    if not org:
        return []

    student = placement.student
    level = placement.recommended_level

    payload = {
        "placement_id": placement.id,
        "track_id": placement.track_id,
        "track_name": placement.track.name,
        "recommended_level_id": level.id if level else None,
        "recommended_level_name": level.name if level else None,
        "reviewed_at": placement.reviewed_at.isoformat() if placement.reviewed_at else None,
    }

    notifications = []
    if active_membership(user=student, organization=org):
        notif = create_notification(
            organization=org,
            event_type=EventType.PLACEMENT_REVIEWED,
            recipient=student,
            title=f"Placement Review Ready: {placement.track.name}",
            summary=(
                f"Your placement evaluation for {placement.track.name} is complete. "
                f"Recommended level: {payload['recommended_level_name'] or 'Assigned'}."
            ),
            payload=payload,
            idempotency_key=f"placement:{placement.id}:reviewed:{student.id}",
            channels=channels,
        )
        notifications.append(notif)

    for link in getattr(student, "parent_links", []).all() if hasattr(student, "parent_links") else []:
        parent = link.parent
        if active_membership(user=parent, organization=org):
            notif = create_notification(
                organization=org,
                event_type=EventType.PLACEMENT_REVIEWED,
                recipient=parent,
                title=f"Placement Review Ready: {student.get_full_name() or student.username}",
                summary=(
                    f"Placement evaluation for {student.get_full_name() or student.username} "
                    f"in {placement.track.name} is complete."
                ),
                payload=payload,
                idempotency_key=f"placement:{placement.id}:reviewed:{parent.id}",
                channels=channels,
            )
            notifications.append(notif)

    return notifications


def notify_progress_ready(
    snapshot_or_assessment,
    *,
    channels: Optional[List[DeliveryChannel]] = None,
) -> List[Notification]:
    """Emit PROGRESS_READY notification for student and parent.

    Internal QC notes, flag reasons, and lead private annotations are strictly stripped.
    """
    org = snapshot_or_assessment.organization
    if not org:
        return []

    student = snapshot_or_assessment.student
    is_snapshot = hasattr(snapshot_or_assessment, "period_start")

    if is_snapshot:
        snapshot = snapshot_or_assessment
        source_type = "snapshot"
        source_id = snapshot.id
        payload = {
            "progress_id": snapshot.id,
            "source_type": "snapshot",
            "track_id": snapshot.track_id,
            "track_name": snapshot.track.name,
            "period_start": snapshot.period_start.isoformat(),
            "period_end": snapshot.period_end.isoformat(),
            "summary": snapshot.summary,
        }
        title_student = f"Progress Report Ready: {snapshot.track.name}"
        summary_text = f"Your progress update for {snapshot.track.name} is now available."
    else:
        assessment = snapshot_or_assessment
        source_type = "assessment"
        source_id = assessment.id
        payload = {
            "progress_id": assessment.id,
            "source_type": "assessment",
            "track_id": assessment.track_id,
            "track_name": assessment.track.name,
            "assessed_at": assessment.assessed_at.isoformat(),
            "summary": assessment.teacher_summary,
        }
        title_student = f"Session Feedback Ready: {assessment.track.name}"
        summary_text = f"Feedback from your recent session in {assessment.track.name} is ready."

    notifications = []
    if active_membership(user=student, organization=org):
        notif = create_notification(
            organization=org,
            event_type=EventType.PROGRESS_READY,
            recipient=student,
            title=title_student,
            summary=summary_text,
            payload=payload,
            idempotency_key=f"progress:{source_type}:{source_id}:{student.id}",
            channels=channels,
        )
        notifications.append(notif)

    for link in getattr(student, "parent_links", []).all() if hasattr(student, "parent_links") else []:
        parent = link.parent
        if active_membership(user=parent, organization=org):
            notif = create_notification(
                organization=org,
                event_type=EventType.PROGRESS_READY,
                recipient=parent,
                title=f"Progress Update: {student.get_full_name() or student.username}",
                summary=(
                    f"A new progress update for {student.get_full_name() or student.username} "
                    f"in {payload['track_name']} is available."
                ),
                payload=payload,
                idempotency_key=f"progress:{source_type}:{source_id}:{parent.id}",
                channels=channels,
            )
            notifications.append(notif)

    return notifications


def send_invitation_email(
    invitation: "organizations.models.OrganizationInvitation",
    raw_token: str,
    *,
    student=None,
    signup_code: str = "",
) -> "organizations.models.InvitationDelivery":
    """Send an invitation email using Django's email infrastructure and record the delivery outcome.

    Invariants:
    - Provider failures are recorded on the InvitationDelivery record.
    - Provider failures NEVER roll back or mutate the invitation record.
    - Provider failures NEVER raise an exception to the caller.
    - Passwords, credentials, and provider secrets are never included in message or delivery.
    """
    import uuid
    from django.conf import settings
    from django.core.mail import send_mail
    from django.utils import timezone as dj_timezone
    from organizations.models import InvitationDelivery

    org = invitation.organization
    frontend_base_url = getattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000").rstrip("/")
    accept_url = f"{frontend_base_url}/accept-invitation?organization={org.id}&token={raw_token}"

    role_phrase = {
        "teacher": "a teacher",
        "parent": "a parent",
        "student": "a student",
        "admin": "an administrator",
    }.get(invitation.role, f"a {invitation.role}")

    subject = f"Invitation to join {org.name}"
    expires_str = invitation.expires_at.strftime("%Y-%m-%d %H:%M UTC") if invitation.expires_at else "7 days"

    if invitation.role == "parent":
        if not student:
            from accounts.models import PendingParentLink
            pending = (
                PendingParentLink.objects.filter(parent_email__iexact=invitation.email)
                .select_related("student")
                .first()
            )
            if pending:
                student = pending.student

        if student:
            code = signup_code or getattr(student, "signup_code", "")
            student_name = f"{student.first_name} {student.last_name}".strip() or student.username
            subject = f"Invitation to join {org.name} as a parent for {student_name}"
            message = (
                f"Assalamu Alaikum,\n\n"
                f"You have been invited to join {org.name} as a parent to oversee your child {student_name} ({student.email}).\n\n"
                f"Because they are under 18, their student account requires parent/guardian verification.\n\n"
                f"Student Code: {code}\n\n"
                f"To accept your invitation and activate their account, please click the link below:\n"
                f"{accept_url}\n\n"
                f"This invitation will expire on {expires_str}.\n"
            )
        else:
            message = (
                f"You have been invited to join {org.name} as {role_phrase}.\n\n"
                f"To accept your invitation, please click the link below:\n"
                f"{accept_url}\n\n"
                f"This invitation will expire on {expires_str}.\n"
            )
    else:
        message = (
            f"You have been invited to join {org.name} as {role_phrase}.\n\n"
            f"To accept your invitation, please click the link below:\n"
            f"{accept_url}\n\n"
            f"This invitation will expire on {expires_str}.\n"
        )

    from_email = getattr(
        settings, "DEFAULT_FROM_EMAIL", "notifications@quranacademy.local"
    )

    delivery = InvitationDelivery.objects.create(
        invitation=invitation,
        channel="email",
        provider="email_smtp",
        status="pending",
        attempt_count=1,
        attempted_at=dj_timezone.now(),
    )

    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=from_email,
            recipient_list=[invitation.email],
            fail_silently=False,
        )
        delivery.status = "sent"
        delivery.provider_message_id = f"email_{uuid.uuid4().hex[:12]}"
        delivery.delivered_at = dj_timezone.now()
        delivery.error_code = ""
        delivery.error_message = ""
    except Exception as exc:
        logger.warning(
            "Failed to send invitation email to %s for invitation %s: %s",
            invitation.email,
            invitation.id,
            exc,
        )
        delivery.status = "failed"
        delivery.error_code = "SMTP_ERROR"
        delivery.error_message = "Email delivery failed."

    delivery.save(
        update_fields=[
            "status",
            "attempt_count",
            "attempted_at",
            "delivered_at",
            "provider_message_id",
            "error_code",
            "error_message",
        ]
    )
    return delivery


def notify_teacher_invitation(
    invitation: "organizations.models.OrganizationInvitation",
    *,
    channels: Optional[List[DeliveryChannel]] = None,
) -> None:
    """Send TEACHER_INVITATION email (backward-compatibility wrapper).

    Strictly excludes auth tokens, credentials, or passwords, but does include
    the invitation token needed to accept the invitation.
    """
    raw_token = getattr(invitation, "raw_token", "")
    send_invitation_email(invitation, raw_token)


def send_parent_guardian_notification_email(
    *,
    student,
    parent_email: str,
    is_existing_parent: bool = False,
    signup_code: str = "",
    organization=None,
) -> bool:
    """Send parent notification or invitation email for a minor student."""
    from django.conf import settings
    from django.core.mail import send_mail

    frontend_base_url = getattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000").rstrip("/")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "notifications@quranacademy.local")

    student_name = f"{student.first_name} {student.last_name}".strip() or student.username
    academy_part = f" at {organization.name}" if organization else " on Quran Academy"

    if is_existing_parent:
        subject = f"Your child {student_name} has linked their account{academy_part}"
        dashboard_url = f"{frontend_base_url}/app/dashboard"
        message = (
            f"Assalamu Alaikum,\n\n"
            f"Your child, {student_name} ({student.email}), has registered{academy_part} and "
            f"linked their account with you as their parent/guardian.\n\n"
            f"You can now monitor their learning and progress from your dashboard:\n"
            f"{dashboard_url}\n"
        )
    else:
        subject = f"Parent Invitation: Link with your child {student_name}{academy_part}"
        register_url = f"{frontend_base_url}/register"
        message = (
            f"Assalamu Alaikum,\n\n"
            f"Your child, {student_name} ({student.email}), has registered as a student{academy_part}.\n\n"
            f"Because they are under 18, their account requires a parent or guardian to oversee "
            f"their learning.\n\n"
            f"Please register as a parent and verify the link:\n"
            f"{register_url}\n\n"
            f"Student Signup Code: {signup_code}\n\n"
            f"If you already have an account, sign in and use the signup code above in your family settings."
        )

    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=from_email,
            recipient_list=[parent_email],
            fail_silently=False,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to send parent notification email to %s for student %s: %s",
            parent_email,
            student.id,
            exc,
        )
        return False


def notify_student_availability_updated(
    student,
    organization,
    actor=None,
    *,
    channels: Optional[List[DeliveryChannel]] = None,
) -> List[Notification]:
    """Emit STUDENT_AVAILABILITY_UPDATED notification to the student's allocated teacher(s).

    Notifies the allocated teacher when student or parent adjusts weekly learning hours,
    allowing the teacher to review the updated schedule and confirm agreement or propose an alternative.
    """
    from organizations.models import StudentEnrollment

    enrollments = StudentEnrollment.objects.filter(
        organization=organization,
        user=student,
        status="active",
        teacher__isnull=False,
    ).select_related("teacher", "track")

    notifications = []
    actor_user = actor or student
    actor_role = getattr(actor_user, "role", "student")
    actor_name = actor_user.get_full_name() or actor_user.username
    student_name = student.get_full_name() or student.username

    for enrollment in enrollments:
        teacher = enrollment.teacher
        if not teacher:
            continue
        if not active_membership(user=teacher, organization=organization):
            continue

        track_name = enrollment.track.name if enrollment.track else "Enrolled Track"
        payload = {
            "student_id": student.id,
            "student_name": student_name,
            "actor_id": actor_user.id,
            "actor_name": actor_name,
            "actor_role": actor_role,
            "track_id": enrollment.track_id,
            "track_name": track_name,
            "enrollment_id": enrollment.id,
        }

        notif = create_notification(
            organization=organization,
            event_type=EventType.STUDENT_AVAILABILITY_UPDATED,
            recipient=teacher,
            title=f"Schedule Adjusted: {student_name}",
            summary=(
                f"{actor_name} ({'Parent' if actor_role == 'parent' else 'Student'}) updated "
                f"weekly availability for {track_name}. Please review and confirm your schedule agreement."
            ),
            payload=payload,
            channels=channels,
        )
        notifications.append(notif)

    return notifications


def notify_schedule_agreement_response(
    enrollment,
    teacher,
    agreed: bool,
    notes: str = "",
    *,
    channels: Optional[List[DeliveryChannel]] = None,
) -> List[Notification]:
    """Notify student and linked parents when allocated teacher responds to schedule agreement."""
    organization = enrollment.organization
    student = enrollment.user
    notifications = []

    teacher_name = teacher.get_full_name() or teacher.username
    student_name = student.get_full_name() or student.username
    track_name = enrollment.track.name if enrollment.track else "Course"

    payload = {
        "enrollment_id": enrollment.id,
        "teacher_id": teacher.id,
        "teacher_name": teacher_name,
        "student_id": student.id,
        "student_name": student_name,
        "agreed": agreed,
        "notes": notes,
        "track_id": enrollment.track_id,
        "track_name": track_name,
    }

    title = (
        f"Schedule Confirmed by {teacher_name}"
        if agreed
        else f"Schedule Alternative Proposed by {teacher_name}"
    )
    summary = (
        f"Ustadh {teacher_name} has agreed to your weekly learning schedule for {track_name}."
        if agreed
        else (
            f"Ustadh {teacher_name} reviewed your schedule for {track_name} and proposed an adjustment: {notes}"
            if notes
            else f"Ustadh {teacher_name} proposed an alternative time for {track_name}."
        )
    )

    # 1. Notify student
    if active_membership(user=student, organization=organization):
        notif = create_notification(
            organization=organization,
            event_type=EventType.SCHEDULE_AGREEMENT_RESPONSE,
            recipient=student,
            title=title,
            summary=summary,
            payload=payload,
            channels=channels,
        )
        notifications.append(notif)

    # 2. Notify linked parents
    for link in getattr(student, "parent_links", []).all() if hasattr(student, "parent_links") else []:
        parent = link.parent
        if active_membership(user=parent, organization=organization):
            notif = create_notification(
                organization=organization,
                event_type=EventType.SCHEDULE_AGREEMENT_RESPONSE,
                recipient=parent,
                title=title,
                summary=summary,
                payload=payload,
                channels=channels,
            )
            notifications.append(notif)

    return notifications
