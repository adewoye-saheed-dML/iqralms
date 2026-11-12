"""Sessional report sheet data generation and PDF creation for students.

Provides multi-subject academic report cards, breakdown of scores across
tracks/levels, and downloadable branded PDFs featuring the academy name and logo.
"""

from decimal import Decimal
import io
import os
import json
from django.utils import timezone as dj_timezone
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.conf import settings

from accounts.models import Role, User, ParentLink
from curriculum.models import Track, Level
from organizations.models import Organization, OrganizationRole, active_membership, StudentEnrollment
from .models import SessionalExam, SessionalExamSubmission, SubmissionStatus


def calculate_letter_grade(percentage: Decimal) -> tuple[str, str]:
    """Return (letter_grade, description) for a given percentage score."""
    if percentage >= Decimal("85.00"):
        return "A", "Distinction"
    elif percentage >= Decimal("70.00"):
        return "B", "Very Good"
    elif percentage >= Decimal("60.00"):
        return "C", "Credit"
    elif percentage >= Decimal("50.00"):
        return "D", "Pass"
    else:
        return "F", "Fail"


def check_report_card_access(user: User, student: User, organization: Organization) -> bool:
    """Verify whether ``user`` has permission to access ``student``'s report sheet.

    Allowed:
    - The student themselves (when enrolled or a member of ``organization``)
    - The parent of the student (when active member and linked via ``children_in_organization``)
    - Academy Owner, Administrator, or Staff
    - Teacher in the organization attached to the student (or lead teacher / examiner)
    """
    if not user or not user.is_authenticated:
        return False

    from accounts.tenancy import children_in_organization
    from organizations.models import OrganizationMembership

    student_in_org = (
        StudentEnrollment.objects.filter(organization=organization, user=student).exists()
        or OrganizationMembership.objects.filter(organization=organization, user=student).exists()
    )
    if not student_in_org:
        return False

    # 1. Student themselves
    if user.id == student.id:
        return True

    # 2. Academy Owner, Admin, or non-family Staff
    membership = active_membership(user=user, organization=organization)
    if membership and (
        membership.role in [OrganizationRole.OWNER, OrganizationRole.ADMIN]
        or (
            membership.role == OrganizationRole.STAFF
            and getattr(user, "role", None) not in {Role.STUDENT, Role.PARENT}
        )
    ):
        return True

    # 3. Teacher in the academy (lead teacher, attached teacher, or examiner for this student)
    if membership and membership.role == OrganizationRole.TEACHER:
        if getattr(user, "role", None) == Role.LEAD:
            return True
        from .services import teacher_is_attached_to_student

        if teacher_is_attached_to_student(user, student, organization):
            return True
        if SessionalExamSubmission.objects.filter(
            exam__organization=organization,
            student=student,
        ).filter(models_q_examiner(user)).exists():
            return True
        return False

    # 4. Parent of the student in this organization
    if user.role == Role.PARENT:
        return children_in_organization(parent=user, organization=organization).filter(pk=student.pk).exists()

    return False


def models_q_examiner(user: User):
    from django.db.models import Q

    return Q(graded_by=user) | Q(exam__created_by=user)


def get_academy_branding_data(organization: Organization | int) -> dict:
    """Retrieve branding metadata (logoUrl, primaryColor, accentColor) from the Organization model."""
    org = (
        organization
        if isinstance(organization, Organization)
        else Organization.objects.filter(pk=organization).first()
    )
    if not org:
        return {}
    return {
        "logoUrl": org.logo_url or "",
        "primaryColor": org.primary_color or "#0f766e",
        "accentColor": org.accent_color or "#f59e0b",
    }


def generate_student_sessional_report_data(
    organization: Organization,
    student_id: int,
    academic_session: str | None = None,
) -> dict:
    """Aggregate student's sessional performance across all offered subjects."""
    from django.http import Http404
    from organizations.models import OrganizationMembership

    student = get_object_or_404(User.objects.filter(role=Role.STUDENT), pk=student_id)
    if not (
        StudentEnrollment.objects.filter(organization=organization, user=student).exists()
        or OrganizationMembership.objects.filter(organization=organization, user=student).exists()
    ):
        raise Http404("Student not found in this academy.")

    # Determine academic session if omitted
    if not academic_session:
        latest_exam = (
            SessionalExam.objects.in_organization(organization)
            .exclude(academic_session="")
            .order_by("-created_at")
            .first()
        )
        academic_session = latest_exam.academic_session if latest_exam else "Current Academic Term"

    # 1. Fetch active subject enrollments
    enrollments = (
        StudentEnrollment.objects.filter(
            organization=organization,
            user=student,
        )
        .select_related("track", "level", "teacher")
        .order_by("track__name")
    )

    # 2. Fetch sessional exam submissions for this student in this academy
    exam_subs = (
        SessionalExamSubmission.objects.filter(
            exam__organization=organization,
            student=student,
        )
        .select_related("exam", "exam__track", "exam__level", "graded_by")
        .prefetch_related("answers", "answers__question")
    )

    if academic_session and academic_session.strip():
        # Match session (case-insensitive)
        exam_subs = exam_subs.filter(exam__academic_session__iexact=academic_session.strip())

    sub_by_track: dict[int, SessionalExamSubmission] = {}
    for sub in exam_subs:
        if sub.exam.track_id:
            sub_by_track[sub.exam.track_id] = sub

    subjects_data = []
    total_obtained = Decimal("0.00")
    total_possible = Decimal("0.00")
    subjects_scored_count = 0

    # Build subject report entries from enrollments
    seen_track_ids = set()
    for enr in enrollments:
        track = enr.track
        if not track:
            continue
        seen_track_ids.add(track.id)

        sub = sub_by_track.get(track.id)
        if sub and sub.total_score is not None:
            marks_obtained = sub.total_score
            max_marks = sub.exam.total_marks or Decimal("100.00")
            pct = sub.percentage or (
                (marks_obtained / max_marks) * Decimal("100.00") if max_marks > Decimal("0.00") else Decimal("0.00")
            )
            letter, desc = calculate_letter_grade(pct)
            passed = sub.passed if sub.passed is not None else (pct >= Decimal("50.00"))
            exam_title = sub.exam.title
            general_feedback = sub.general_feedback or "Completed evaluation."
            exam_id = sub.exam.id

            q_breakdown = []
            for ans in sub.answers.all().order_by("question__question_number"):
                q = ans.question
                q_breakdown.append({
                    "question_number": q.question_number,
                    "question_text": q.question_text,
                    "question_type": q.question_type,
                    "marks_allotted": float(q.marks_allotted),
                    "marks_awarded": float(ans.marks_awarded) if ans.marks_awarded is not None else 0.0,
                    "selected_option": ans.selected_option,
                    "teacher_comment": ans.teacher_comment,
                })

            total_obtained += marks_obtained
            total_possible += max_marks
            subjects_scored_count += 1
        else:
            marks_obtained = Decimal("0.00")
            max_marks = Decimal("100.00")
            pct = Decimal("0.00")
            letter = "-"
            passed = False
            exam_title = "Evaluation Pending"
            general_feedback = "No graded examination submission recorded for this session yet."
            exam_id = None
            q_breakdown = []

        teacher_name = (
            f"{enr.teacher.first_name} {enr.teacher.last_name}".strip() or enr.teacher.username
            if enr.teacher
            else "Assigned Faculty"
        )

        subjects_data.append({
            "track_id": track.id,
            "track_name": track.name,
            "level_id": enr.level_id,
            "level_name": enr.level.name if enr.level else "All Levels",
            "teacher_name": teacher_name,
            "exam_id": exam_id,
            "exam_title": exam_title,
            "academic_session": academic_session,
            "marks_obtained": float(marks_obtained),
            "total_marks": float(max_marks),
            "percentage": float(pct),
            "grade": letter,
            "passed": passed,
            "general_feedback": general_feedback,
            "questions_breakdown": q_breakdown,
        })

    # Also include any exam submissions for tracks not explicitly listed in active enrollments
    for sub in exam_subs:
        if sub.exam.track_id and sub.exam.track_id not in seen_track_ids:
            track = sub.exam.track
            marks_obtained = sub.total_score or Decimal("0.00")
            max_marks = sub.exam.total_marks or Decimal("100.00")
            pct = sub.percentage or (
                (marks_obtained / max_marks) * Decimal("100.00") if max_marks > Decimal("0.00") else Decimal("0.00")
            )
            letter, desc = calculate_letter_grade(pct)
            passed = sub.passed if sub.passed is not None else (pct >= Decimal("50.00"))

            q_breakdown = []
            for ans in sub.answers.all().order_by("question__question_number"):
                q = ans.question
                q_breakdown.append({
                    "question_number": q.question_number,
                    "question_text": q.question_text,
                    "question_type": q.question_type,
                    "marks_allotted": float(q.marks_allotted),
                    "marks_awarded": float(ans.marks_awarded) if ans.marks_awarded is not None else 0.0,
                    "selected_option": ans.selected_option,
                    "teacher_comment": ans.teacher_comment,
                })

            total_obtained += marks_obtained
            total_possible += max_marks
            subjects_scored_count += 1

            subjects_data.append({
                "track_id": track.id,
                "track_name": track.name,
                "level_id": sub.exam.level_id,
                "level_name": sub.exam.level.name if sub.exam.level else "All Levels",
                "teacher_name": sub.graded_by.get_full_name() if sub.graded_by else "Examiner",
                "exam_id": sub.exam.id,
                "exam_title": sub.exam.title,
                "academic_session": academic_session,
                "marks_obtained": float(marks_obtained),
                "total_marks": float(max_marks),
                "percentage": float(pct),
                "grade": letter,
                "passed": passed,
                "general_feedback": sub.general_feedback or "Exam graded.",
                "questions_breakdown": q_breakdown,
            })
            seen_track_ids.add(track.id)

    # Compute overall performance
    overall_pct = (
        (total_obtained / total_possible) * Decimal("100.00")
        if total_possible > Decimal("0.00")
        else Decimal("0.00")
    )
    overall_grade, overall_desc = calculate_letter_grade(overall_pct)
    if subjects_scored_count == 0:
        overall_status = "PENDING EVALUATION"
    elif overall_pct >= Decimal("85.00"):
        overall_status = "PASSED WITH DISTINCTION"
    elif overall_pct >= Decimal("50.00"):
        overall_status = "PASSED / PROMOTED"
    else:
        overall_status = "FAILED / NEEDS IMPROVEMENT"

    branding = get_academy_branding_data(organization)
    logo_url = branding.get("logoUrl") or ""

    student_name = f"{student.first_name} {student.last_name}".strip() or student.username

    return {
        "student": {
            "id": student.id,
            "full_name": student_name,
            "username": student.username,
            "email": student.email,
            "is_minor": getattr(student, "is_minor", False),
        },
        "organization": {
            "id": organization.id,
            "name": organization.name,
            "slug": organization.slug,
            "timezone": organization.timezone,
            "logo_url": logo_url,
            "primary_color": branding.get("primaryColor", "#0f766e"),
        },
        "academic_session": academic_session,
        "subjects": subjects_data,
        "summary": {
            "total_subjects": len(subjects_data),
            "subjects_evaluated": subjects_scored_count,
            "total_marks_obtained": float(total_obtained),
            "total_marks_possible": float(total_possible),
            "overall_percentage": round(float(overall_pct), 2),
            "overall_grade": overall_grade,
            "overall_grade_description": overall_desc,
            "overall_status": overall_status,
        },
        "grading_scale": [
            {"range": "85.00% – 100.00%", "grade": "A", "description": "Distinction"},
            {"range": "70.00% – 84.99%", "grade": "B", "description": "Very Good"},
            {"range": "60.00% – 69.99%", "grade": "C", "description": "Credit"},
            {"range": "50.00% – 59.99%", "grade": "D", "description": "Pass"},
            {"range": "Below 50.00%", "grade": "F", "description": "Fail"},
        ],
        "issued_at": dj_timezone.now().isoformat(),
    }


def generate_sessional_report_pdf(report_data: dict) -> bytes:
    """Generate a clean, high-resolution official report sheet PDF using ReportLab."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (
        SimpleDocTemplate,
        Paragraph,
        Spacer,
        Table,
        TableStyle,
        KeepTogether,
        HRFlowable,
    )

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36,
    )

    styles = getSampleStyleSheet()

    # Custom styles
    primary_color = colors.HexColor(report_data.get("organization", {}).get("primary_color") or "#0f766e")
    navy_dark = colors.HexColor("#1e293b")
    slate_gray = colors.HexColor("#64748b")
    border_color = colors.HexColor("#cbd5e1")
    light_bg = colors.HexColor("#f8fafc")

    title_style = ParagraphStyle(
        "OrgTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=20,
        leading=24,
        textColor=primary_color,
        alignment=1,  # Center
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "SubTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=16,
        textColor=navy_dark,
        alignment=1,
        spaceAfter=2,
    )
    session_style = ParagraphStyle(
        "SessionTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=14,
        textColor=slate_gray,
        alignment=1,
        spaceAfter=12,
    )
    section_heading = ParagraphStyle(
        "SectionHeading",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=16,
        textColor=navy_dark,
        spaceBefore=8,
        spaceAfter=6,
    )
    cell_style = ParagraphStyle(
        "CellNormal",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=navy_dark,
    )
    cell_bold = ParagraphStyle(
        "CellBold",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=navy_dark,
    )
    cell_header = ParagraphStyle(
        "CellHeader",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=colors.white,
    )
    cell_status_pass = ParagraphStyle(
        "CellPass",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#15803d"),
    )
    cell_status_fail = ParagraphStyle(
        "CellFail",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#b91c1c"),
    )

    story = []

    org_name = report_data.get("organization", {}).get("name", "Quran Academy")
    session_name = report_data.get("academic_session", "Sessional Term")

    # Header
    story.append(Paragraph(org_name.upper(), title_style))
    story.append(Paragraph("OFFICIAL SESSIONAL REPORT SHEET", subtitle_style))
    story.append(Paragraph(f"Academic Term / Session: {session_name}", session_style))
    story.append(HRFlowable(width="100%", thickness=1.5, color=primary_color, spaceAfter=12))

    # Student Info Box
    student = report_data.get("student", {})
    issue_date = report_data.get("issued_at", "")[:10]

    info_data = [
        [
            Paragraph("<b>Student Name:</b>", cell_style),
            Paragraph(student.get("full_name", "-"), cell_bold),
            Paragraph("<b>Academic Session:</b>", cell_style),
            Paragraph(session_name, cell_bold),
        ],
        [
            Paragraph("<b>Student ID / Username:</b>", cell_style),
            Paragraph(student.get("username", "-"), cell_bold),
            Paragraph("<b>Date of Issuance:</b>", cell_style),
            Paragraph(issue_date, cell_bold),
        ],
    ]
    info_table = Table(info_data, colWidths=[110, 160, 110, 160])
    info_table.setStyle(
        TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), light_bg),
            ("BOX", (0, 0), (-1, -1), 0.75, border_color),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, border_color),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ])
    )
    story.append(info_table)
    story.append(Spacer(1, 14))

    # Subjects Performance Summary Table
    story.append(Paragraph("SUBJECT PERFORMANCE SUMMARY", section_heading))

    subjects = report_data.get("subjects", [])
    table_data = [
        [
            Paragraph("Subject / Track", cell_header),
            Paragraph("Level", cell_header),
            Paragraph("Exam Title", cell_header),
            Paragraph("Marks", cell_header),
            Paragraph("Score (%)", cell_header),
            Paragraph("Grade", cell_header),
            Paragraph("Status", cell_header),
        ]
    ]

    for subj in subjects:
        is_pass = subj.get("passed", False)
        status_para = (
            Paragraph("PASSED", cell_status_pass)
            if is_pass
            else Paragraph("RE-EVAL" if subj.get("grade") == "-" else "FAILED", cell_status_fail)
        )
        score_str = f"{subj.get('marks_obtained', 0):.1f} / {subj.get('total_marks', 0):.0f}"
        pct_str = f"{subj.get('percentage', 0):.1f}%" if subj.get("grade") != "-" else "-"

        table_data.append([
            Paragraph(subj.get("track_name", "-"), cell_bold),
            Paragraph(subj.get("level_name", "-"), cell_style),
            Paragraph(subj.get("exam_title", "-"), cell_style),
            Paragraph(score_str, cell_style),
            Paragraph(pct_str, cell_bold),
            Paragraph(subj.get("grade", "-"), cell_bold),
            status_para,
        ])

    if len(table_data) == 1:
        table_data.append([
            Paragraph("No subjects registered for this session", cell_style),
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
        ])

    subj_table = Table(table_data, colWidths=[100, 75, 135, 75, 55, 45, 55])
    subj_table.setStyle(
        TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), primary_color),
            ("BOX", (0, 0), (-1, -1), 0.75, border_color),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, border_color),
            ("ALIGN", (3, 1), (5, -1), "CENTER"),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, light_bg]),
        ])
    )
    story.append(subj_table)
    story.append(Spacer(1, 12))

    # Detailed Score Breakdown (Questions & Components)
    has_breakdown = any(len(s.get("questions_breakdown", [])) > 0 for s in subjects)
    if has_breakdown:
        story.append(Paragraph("DETAILED EVALUATION BREAKDOWN", section_heading))
        q_table_data = [
            [
                Paragraph("Subject", cell_header),
                Paragraph("Q#", cell_header),
                Paragraph("Question / Component Prompt", cell_header),
                Paragraph("Type", cell_header),
                Paragraph("Allotted", cell_header),
                Paragraph("Awarded", cell_header),
                Paragraph("Examiner Remarks", cell_header),
            ]
        ]
        for subj in subjects:
            for q in subj.get("questions_breakdown", []):
                q_prompt = q.get("question_text", "")
                if len(q_prompt) > 80:
                    q_prompt = q_prompt[:77] + "..."
                type_label = q.get("question_type", "").replace("_", " ").title()
                q_table_data.append([
                    Paragraph(subj.get("track_name", "-"), cell_style),
                    Paragraph(f"Q{q.get('question_number', 1)}", cell_bold),
                    Paragraph(q_prompt, cell_style),
                    Paragraph(type_label, cell_style),
                    Paragraph(f"{q.get('marks_allotted', 0):.1f}", cell_style),
                    Paragraph(f"{q.get('marks_awarded', 0):.1f}", cell_bold),
                    Paragraph(q.get("teacher_comment") or "Satisfactory", cell_style),
                ])

        q_table = Table(q_table_data, colWidths=[80, 30, 160, 65, 45, 45, 115])
        q_table.setStyle(
            TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), navy_dark),
                ("BOX", (0, 0), (-1, -1), 0.75, border_color),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, border_color),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, light_bg]),
            ])
        )
        story.append(q_table)
        story.append(Spacer(1, 12))

    # Overall Session Summary Box
    summary = report_data.get("summary", {})
    story.append(Paragraph("CUMULATIVE SESSION SUMMARY", section_heading))

    summary_data = [
        [
            Paragraph("<b>Total Subjects Taken:</b>", cell_style),
            Paragraph(str(summary.get("total_subjects", 0)), cell_bold),
            Paragraph("<b>Cumulative Average:</b>", cell_style),
            Paragraph(f"{summary.get('overall_percentage', 0):.2f}%", cell_bold),
        ],
        [
            Paragraph("<b>Total Marks Scored:</b>", cell_style),
            Paragraph(
                f"{summary.get('total_marks_obtained', 0):.1f} / {summary.get('total_marks_possible', 0):.1f}",
                cell_bold,
            ),
            Paragraph("<b>Overall Letter Grade:</b>", cell_style),
            Paragraph(
                f"{summary.get('overall_grade', '-')} ({summary.get('overall_grade_description', '')})",
                cell_bold,
            ),
        ],
        [
            Paragraph("<b>Academic Standing:</b>", cell_style),
            Paragraph(f"<b>{summary.get('overall_status', 'PROMOTED')}</b>", cell_status_pass),
            Paragraph("<b>Institution:</b>", cell_style),
            Paragraph(org_name, cell_style),
        ],
    ]
    summary_table = Table(summary_data, colWidths=[130, 140, 130, 140])
    summary_table.setStyle(
        TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), light_bg),
            ("BOX", (0, 0), (-1, -1), 1, primary_color),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, border_color),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ])
    )
    story.append(summary_table)
    story.append(Spacer(1, 14))

    # Official Grading Scale & Performance Criteria Key
    story.append(Paragraph("OFFICIAL GRADING SCALE & EVALUATION KEY", section_heading))
    scale_data = [
        [
            Paragraph("Percentage Range", cell_header),
            Paragraph("Grade", cell_header),
            Paragraph("Classification", cell_header),
            Paragraph("Academic Performance Standard & Remarks", cell_header),
        ],
        [
            Paragraph("85.00% – 100.00%", cell_bold),
            Paragraph("A", cell_bold),
            Paragraph("Distinction", cell_style),
            Paragraph("Demonstrates exceptional mastery, thorough comprehension & retention", cell_style),
        ],
        [
            Paragraph("70.00% – 84.99%", cell_bold),
            Paragraph("B", cell_bold),
            Paragraph("Very Good", cell_style),
            Paragraph("Strong competence, sound knowledge & consistent performance across topics", cell_style),
        ],
        [
            Paragraph("60.00% – 69.99%", cell_bold),
            Paragraph("C", cell_bold),
            Paragraph("Credit", cell_style),
            Paragraph("Satisfactory understanding of core concepts; minor refinement recommended", cell_style),
        ],
        [
            Paragraph("50.00% – 59.99%", cell_bold),
            Paragraph("D", cell_bold),
            Paragraph("Pass", cell_style),
            Paragraph("Attained minimum passing threshold; regular revision and practice advised", cell_style),
        ],
        [
            Paragraph("Below 50.00%", cell_status_fail),
            Paragraph("F", cell_status_fail),
            Paragraph("Fail", cell_status_fail),
            Paragraph("Did not attain passing threshold (Failed). Re-evaluation or remedial study required", cell_status_fail),
        ],
    ]
    scale_table = Table(scale_data, colWidths=[120, 50, 95, 275])
    scale_table.setStyle(
        TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), navy_dark),
            ("BOX", (0, 0), (-1, -1), 0.75, border_color),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, border_color),
            ("ALIGN", (1, 1), (1, -1), "CENTER"),
            ("TOPPADDING", (0, 0), (-1, -1), 3.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, light_bg]),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#fef2f2")),
        ])
    )
    story.append(scale_table)
    story.append(Spacer(1, 16))

    # Official Seal and Signature Lines
    sig_data = [
        [
            Paragraph("____________________________<br/><b>Assigned Faculty / Teacher</b>", cell_style),
            Paragraph("____________________________<br/><b>Academy Director / Principal</b>", cell_style),
            Paragraph("[ OFFICIAL ACADEMY SEAL ]<br/><b>Verified Authenticated Record</b>", cell_style),
        ]
    ]
    sig_table = Table(sig_data, colWidths=[180, 180, 180])
    sig_table.setStyle(
        TableStyle([
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("TOPPADDING", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ])
    )
    story.append(KeepTogether([sig_table]))
    story.append(Spacer(1, 10))

    # Footer note
    footer_style = ParagraphStyle(
        "FooterNote",
        parent=styles["Normal"],
        fontName="Helvetica-Oblique",
        fontSize=7.5,
        textColor=slate_gray,
        alignment=1,
    )
    story.append(
        Paragraph(
            f"This academic report card was issued electronically by {org_name} via Iqra LMS on {issue_date}.",
            footer_style,
        )
    )

    doc.build(story)
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes
