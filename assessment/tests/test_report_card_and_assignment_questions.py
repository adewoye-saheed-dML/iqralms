"""Unit tests for multi-question assignments and student sessional report cards.

Asserts:
1. Teachers can create assignments with structured questions (objective, recitation, written)
   with marks allotted, and NO owner review or approval is needed.
2. Students can submit answers per question, and teachers can grade per question.
3. Students and parents of minor students can view the sessional report card and download branded PDF.
4. Unauthorized users or strangers cannot access a student's report card.
"""

from decimal import Decimal
import io
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Role, User, ParentLink
from curriculum.models import Track, Level, TeacherTrack
from organizations.models import (
    Organization,
    OrganizationRole,
    OrganizationMembership,
    MembershipStatus,
    StudentEnrollment,
)

from assessment.models import (
    StudentAssignment,
    AssignmentSubmission,
    AssignmentQuestion,
    AssignmentQuestionAnswer,
    QuestionType,
    SubmissionStatus,
    SessionalExam,
    SessionalExamQuestion,
    SessionalExamSubmission,
    ExamQuestionAnswer,
    SessionalExamStatus,
)


class AssignmentQuestionsAndReportCardTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Al-Furqan Academy", slug="al-furqan-test", timezone="UTC")
        self.owner = User.objects.create_user(username="owner_rc", role=Role.LEAD)
        OrganizationMembership.objects.create(
            organization=self.org, user=self.owner, role=OrganizationRole.OWNER, status=MembershipStatus.ACTIVE
        )

        self.teacher = User.objects.create_user(username="teacher_rc", role=Role.SUB)
        self.teacher_membership = OrganizationMembership.objects.create(
            organization=self.org, user=self.teacher, role=OrganizationRole.TEACHER, status=MembershipStatus.ACTIVE
        )

        self.student = User.objects.create_user(username="student_rc", role=Role.STUDENT, is_minor=True)
        OrganizationMembership.objects.create(
            organization=self.org, user=self.student, role=OrganizationRole.STUDENT, status=MembershipStatus.ACTIVE
        )

        self.parent = User.objects.create_user(username="parent_rc", role=Role.PARENT)
        OrganizationMembership.objects.create(
            organization=self.org, user=self.parent, role=OrganizationRole.PARENT, status=MembershipStatus.ACTIVE
        )
        ParentLink.objects.create(parent=self.parent, student=self.student)

        self.stranger = User.objects.create_user(username="stranger_rc", role=Role.PARENT)
        OrganizationMembership.objects.create(
            organization=self.org, user=self.stranger, role=OrganizationRole.PARENT, status=MembershipStatus.ACTIVE
        )

        # Subjects
        self.tajweed = Track.objects.create(organization=self.org, name="Tajweed & Phonetics", slug="tajweed-rc")
        self.tajweed_level = Level.objects.create(track=self.tajweed, name="Level 1", order=1)
        self.hifz = Track.objects.create(organization=self.org, name="Quran Memorization", slug="hifz-rc")
        self.hifz_level = Level.objects.create(track=self.hifz, name="Juz Amma", order=1)

        # Authorize teacher for tracks
        TeacherTrack.objects.create(membership=self.teacher_membership, track=self.tajweed)
        TeacherTrack.objects.create(membership=self.teacher_membership, track=self.hifz)

        # Enroll student in subjects
        StudentEnrollment.objects.create(
            organization=self.org,
            user=self.student,
            track=self.tajweed,
            level=self.tajweed_level,
            teacher=self.teacher,
            status="active",
        )
        StudentEnrollment.objects.create(
            organization=self.org,
            user=self.student,
            track=self.hifz,
            level=self.hifz_level,
            teacher=self.teacher,
            status="active",
        )

    def test_teacher_creates_multi_question_assignment_without_owner_approval(self):
        """Teachers can create assignments with structured questions; no owner review needed."""
        self.client.force_authenticate(user=self.teacher)
        payload = {
            "title": "Tajweed Rules Mid-Week Practice",
            "description": "Answer the multiple choice and recitation exercises.",
            "track": self.tajweed.id,
            "level": self.tajweed_level.id,
            "max_score": 30,
            "questions": [
                {
                    "question_number": 1,
                    "question_text": "Identify the type of Noon Saakinah in 'من يقول'",
                    "question_type": "objective",
                    "marks_allotted": "10.00",
                    "options": [
                        {"id": "A", "text": "Izhaar"},
                        {"id": "B", "text": "Idghaam with Ghunnah"},
                        {"id": "C", "text": "Ikhfaa"},
                    ],
                    "correct_answer": "B",
                },
                {
                    "question_number": 2,
                    "question_text": "Recite Surah Al-Fatiha verses 1 to 4 with proper tajweed.",
                    "question_type": "oral_recitation",
                    "marks_allotted": "20.00",
                    "surah_number": 1,
                    "ayah_start": 1,
                    "ayah_end": 4,
                },
            ],
        }
        res = self.client.post(f"/api/assessment/organizations/{self.org.id}/assignments/", payload, format="json")
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        assignment_id = res.data["id"]

        assignment = StudentAssignment.objects.get(pk=assignment_id)
        self.assertEqual(assignment.question_count, 2)
        self.assertEqual(assignment.computed_total_marks, Decimal("30.00"))

        # Verify questions were saved
        q1 = assignment.questions.get(question_number=1)
        self.assertEqual(q1.question_type, "objective")
        self.assertEqual(q1.correct_answer, "B")
        self.assertEqual(q1.marks_allotted, Decimal("10.00"))

        # Student submits answers
        self.client.force_authenticate(user=self.student)
        submit_payload = {
            "answers": [
                {
                    "question_id": q1.id,
                    "selected_option": "B",
                    "written_response": "",
                },
                {
                    "question_id": assignment.questions.get(question_number=2).id,
                    "written_response": "Recited aloud during session.",
                },
            ]
        }
        sub_res = self.client.post(
            f"/api/assessment/organizations/{self.org.id}/assignments/{assignment_id}/submit/",
            submit_payload,
            format="json",
        )
        self.assertEqual(sub_res.status_code, status.HTTP_201_CREATED)
        sub_id = sub_res.data["id"]

        sub = AssignmentSubmission.objects.get(pk=sub_id)
        # Verify auto-grading of MCQ question
        ans_q1 = sub.question_answers.get(question=q1)
        self.assertEqual(ans_q1.marks_awarded, Decimal("10.00"))

        # Teacher grades the remaining question
        self.client.force_authenticate(user=self.teacher)
        q2 = assignment.questions.get(question_number=2)
        grade_payload = {
            "question_grades": [
                {
                    "question_id": q2.id,
                    "marks_awarded": "18.00",
                    "teacher_comment": "Excellent makharij and fluent recitation.",
                }
            ],
            "teacher_feedback": "Great overall homework performance!",
        }
        grade_res = self.client.post(
            f"/api/assessment/organizations/{self.org.id}/submissions/{sub_id}/grade/",
            grade_payload,
            format="json",
        )
        self.assertEqual(grade_res.status_code, status.HTTP_200_OK)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubmissionStatus.GRADED)
        self.assertEqual(sub.score, Decimal("28.00"))  # 10 + 18

    def test_sessional_report_card_json_and_pdf_download_for_student_and_parent(self):
        """Student and parent of minor ward can view sessional report card and download PDF."""
        # Setup an approved and published sessional exam with student submission
        exam = SessionalExam.objects.create(
            organization=self.org,
            created_by=self.teacher,
            title="First Term Examination",
            academic_session="2026/2027 First Term",
            track=self.tajweed,
            level=self.tajweed_level,
            total_marks=Decimal("100.00"),
            passing_marks=Decimal("50.00"),
            status=SessionalExamStatus.PUBLISHED,
        )
        q1 = SessionalExamQuestion.objects.create(
            exam=exam,
            question_number=1,
            question_text="Recite Surah An-Naba verses 1-10",
            marks_allotted=Decimal("50.00"),
            question_type=QuestionType.ORAL_RECITATION,
        )
        q2 = SessionalExamQuestion.objects.create(
            exam=exam,
            question_number=2,
            question_text="Rules of Meem Saakinah MCQ",
            marks_allotted=Decimal("50.00"),
            question_type=QuestionType.OBJECTIVE,
            options=[{"id": "A", "text": "3 Rules"}, {"id": "B", "text": "5 Rules"}],
            correct_answer="A",
        )
        sub = SessionalExamSubmission.objects.create(
            exam=exam,
            student=self.student,
            graded_by=self.teacher,
            status=SubmissionStatus.GRADED,
            total_score=Decimal("85.00"),
            percentage=Decimal("85.00"),
            passed=True,
            general_feedback="Outstanding recitation with accurate tajweed.",
        )
        ExamQuestionAnswer.objects.create(
            submission=sub,
            question=q1,
            marks_awarded=Decimal("45.00"),
            teacher_comment="Very good ghunnah and qalqalah.",
        )
        ExamQuestionAnswer.objects.create(
            submission=sub,
            question=q2,
            selected_option="A",
            marks_awarded=Decimal("40.00"),
            teacher_comment="Solid theoretical understanding.",
        )

        # 1. Student requests their report card JSON
        self.client.force_authenticate(user=self.student)
        res = self.client.get(
            f"/api/assessment/organizations/{self.org.id}/students/{self.student.id}/report-card/?academic_session=2026/2027 First Term"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["student"]["username"], self.student.username)
        self.assertEqual(res.data["academic_session"], "2026/2027 First Term")
        self.assertGreaterEqual(len(res.data["subjects"]), 1)
        tajweed_subj = next((s for s in res.data["subjects"] if s["track_id"] == self.tajweed.id), None)
        self.assertIsNotNone(tajweed_subj)
        self.assertEqual(tajweed_subj["grade"], "A")
        self.assertEqual(tajweed_subj["percentage"], 85.0)
        self.assertIn("grading_scale", res.data)
        grades = [g["grade"] for g in res.data["grading_scale"]]
        self.assertEqual(grades, ["A", "B", "C", "D", "F"])
        fail_tier = next(g for g in res.data["grading_scale"] if g["grade"] == "F")
        self.assertEqual(fail_tier["description"], "Fail")
        self.assertEqual(fail_tier["range"], "Below 50.00%")

        # 2. Parent of minor student downloads the PDF report card
        self.client.force_authenticate(user=self.parent)
        pdf_res = self.client.get(
            f"/api/assessment/organizations/{self.org.id}/students/{self.student.id}/report-card/download/?academic_session=2026/2027 First Term"
        )
        self.assertEqual(pdf_res.status_code, status.HTTP_200_OK)
        self.assertEqual(pdf_res["Content-Type"], "application/pdf")
        self.assertTrue(pdf_res.content.startswith(b"%PDF"))

        # 3. Stranger parent cannot access report card
        self.client.force_authenticate(user=self.stranger)
        unauth_res = self.client.get(
            f"/api/assessment/organizations/{self.org.id}/students/{self.student.id}/report-card/"
        )
        self.assertEqual(unauth_res.status_code, status.HTTP_403_FORBIDDEN)
