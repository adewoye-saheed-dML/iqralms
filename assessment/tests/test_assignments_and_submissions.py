"""Unit tests for Continuous Assignments and Student Submissions."""

import io
from decimal import Decimal
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import ParentLink, Role, User
from assessment.models import (
    AssignmentSubmission,
    StudentAssignment,
    SubmissionStatus,
    SubmissionType,
)
from curriculum.models import Track
from organizations.models import (
    EnrollmentStatus,
    MembershipStatus,
    Organization,
    OrganizationMembership,
    OrganizationRole,
    StudentEnrollment,
)


class AssignmentAndSubmissionTests(APITestCase):
    def setUp(self):
        # 1. Create Organization
        self.org = Organization.objects.create(name="Al-Furqan Academy", slug="al-furqan", timezone="UTC")
        self.other_org = Organization.objects.create(name="Other Academy", slug="other", timezone="UTC")

        # 2. Create Track
        self.track = Track.objects.create(organization=self.org, name="Tajweed Track", slug="tajweed")

        # 3. Create Users
        self.owner = User.objects.create_user(username="owner1", role=Role.LEAD)
        OrganizationMembership.objects.create(
            user=self.owner, organization=self.org, role=OrganizationRole.OWNER, status=MembershipStatus.ACTIVE
        )

        self.teacher = User.objects.create_user(username="teacher1", role=Role.SUB)
        self.teacher_membership = OrganizationMembership.objects.create(
            user=self.teacher, organization=self.org, role=OrganizationRole.TEACHER, status=MembershipStatus.ACTIVE
        )
        from curriculum.models import TeacherTrack
        TeacherTrack.objects.create(
            membership=self.teacher_membership,
            track=self.track,
            active=True,
        )

        self.student = User.objects.create_user(username="student1", role=Role.STUDENT)
        OrganizationMembership.objects.create(
            user=self.student, organization=self.org, role=OrganizationRole.STAFF, status=MembershipStatus.ACTIVE
        )
        StudentEnrollment.objects.create(
            user=self.student, organization=self.org, teacher=self.teacher, track=self.track, status=EnrollmentStatus.ACTIVE
        )

        self.parent = User.objects.create_user(username="parent1", role=Role.PARENT)
        OrganizationMembership.objects.create(
            user=self.parent, organization=self.org, role=OrganizationRole.STAFF, status=MembershipStatus.ACTIVE
        )
        ParentLink.objects.create(parent=self.parent, student=self.student)

        self.stranger = User.objects.create_user(username="stranger", role=Role.STUDENT)
        OrganizationMembership.objects.create(
            user=self.stranger, organization=self.other_org, role=OrganizationRole.STAFF, status=MembershipStatus.ACTIVE
        )
        StudentEnrollment.objects.create(
            user=self.stranger, organization=self.other_org, status=EnrollmentStatus.ACTIVE
        )

    def test_teacher_can_create_assignment(self):
        self.client.force_authenticate(user=self.teacher)
        url = f"/api/assessment/organizations/{self.org.id}/assignments/"
        payload = {
            "title": "Surah Al-Fatihah Recitation Practice",
            "description": "Recite with proper makhraj and tajweed rules.",
            "submission_type": SubmissionType.AUDIO_RECITATION,
            "surah_number": 1,
            "ayah_start": 1,
            "ayah_end": 7,
            "max_score": 100,
            "track": self.track.id,
        }
        res = self.client.post(url, payload)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["title"], "Surah Al-Fatihah Recitation Practice")
        self.assertEqual(res.data["created_by"]["username"], "teacher1")

    def test_student_cannot_create_assignment(self):
        self.client.force_authenticate(user=self.student)
        url = f"/api/assessment/organizations/{self.org.id}/assignments/"
        payload = {"title": "Illegal Assignment", "submission_type": "written_text"}
        res = self.client.post(url, payload)
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_student_can_submit_and_teacher_can_grade(self):
        # 1. Create Assignment
        assignment = StudentAssignment.objects.create(
            organization=self.org,
            created_by=self.teacher,
            title="Ayatul Kursi Memorization",
            submission_type=SubmissionType.MIXED,
            surah_number=2,
            ayah_start=255,
            ayah_end=255,
            max_score=100,
        )

        # 2. Student Submits
        self.client.force_authenticate(user=self.student)
        submit_url = f"/api/assessment/organizations/{self.org.id}/assignments/{assignment.id}/submit/"
        submit_payload = {
            "written_response": "I recited Ayatul Kursi from memory focusing on the madd letters.",
        }
        res = self.client.post(submit_url, submit_payload)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        submission_id = res.data["id"]
        self.assertEqual(res.data["status"], SubmissionStatus.SUBMITTED)

        # 3. Teacher Grades
        self.client.force_authenticate(user=self.teacher)
        grade_url = f"/api/assessment/organizations/{self.org.id}/submissions/{submission_id}/grade/"
        grade_payload = {
            "score": "95.00",
            "teacher_feedback": "Masha Allah, excellent pronunciation and smooth recitation!",
            "rubric_scores": [{"criterion_name": "Makhraj", "score": 5, "comment": "Clear letters"}],
        }
        grade_res = self.client.post(grade_url, grade_payload, format="json")
        self.assertEqual(grade_res.status_code, status.HTTP_200_OK)
        self.assertEqual(grade_res.data["status"], SubmissionStatus.GRADED)
        self.assertEqual(grade_res.data["score"], "95.00")
        self.assertEqual(grade_res.data["graded_by"]["username"], "teacher1")

    def test_parent_and_student_ward_progress(self):
        assignment = StudentAssignment.objects.create(
            organization=self.org,
            created_by=self.teacher,
            title="Tajweed Noon Sakinah Test",
            max_score=100,
        )
        submission = AssignmentSubmission.objects.create(
            assignment=assignment,
            student=self.student,
            written_response="Test response",
            status=SubmissionStatus.GRADED,
            score=Decimal("90.00"),
            teacher_feedback="Great job!",
            graded_by=self.teacher,
            graded_at=timezone.now(),
        )

        # Parent views ward progress
        self.client.force_authenticate(user=self.parent)
        url = f"/api/assessment/organizations/{self.org.id}/ward-progress/?student_id={self.student.id}"
        res = self.client.get(url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["total_assigned"], 1)
        self.assertEqual(res.data["total_graded"], 1)
        self.assertEqual(res.data["average_score_pct"], 90.0)
        self.assertEqual(len(res.data["recent_submissions"]), 1)

    def test_owner_can_view_all_academy_submissions(self):
        assignment = StudentAssignment.objects.create(
            organization=self.org,
            created_by=self.teacher,
            title="Homework 1",
            max_score=100,
        )
        AssignmentSubmission.objects.create(
            assignment=assignment,
            student=self.student,
            written_response="Submission 1",
            status=SubmissionStatus.SUBMITTED,
        )

        self.client.force_authenticate(user=self.owner)
        url = f"/api/assessment/organizations/{self.org.id}/submissions/"
        res = self.client.get(url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data), 1)

    def test_cross_tenant_isolation(self):
        assignment = StudentAssignment.objects.create(
            organization=self.org,
            created_by=self.teacher,
            title="Academy A Task",
            max_score=100,
        )
        self.client.force_authenticate(user=self.stranger)
        url = f"/api/assessment/organizations/{self.org.id}/assignments/{assignment.id}/submit/"
        res = self.client.post(url, {"written_response": "Illegal submission"})
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_submission_with_audio_and_attachment_streaming(self):
        # 1. Create Assignment with Resource File
        self.client.force_authenticate(user=self.teacher)
        res_file = SimpleUploadedFile("assignment_guide.pdf", b"%PDF-1.4 sample content", content_type="application/pdf")
        assignment_url = f"/api/assessment/organizations/{self.org.id}/assignments/"
        assignment_res = self.client.post(
            assignment_url,
            {
                "title": "Recitation with Audio & PDF",
                "submission_type": SubmissionType.AUDIO_RECITATION,
                "resource_file": res_file,
                "max_score": 100,
            },
            format="multipart",
        )
        self.assertEqual(assignment_res.status_code, status.HTTP_201_CREATED)
        assignment_id = assignment_res.data["id"]
        self.assertIn(f"/api/assessment/organizations/{self.org.id}/assignments/{assignment_id}/resource/", assignment_res.data["resource_file"])

        # 2. Verify Assignment Resource Download
        res_download_url = f"/api/assessment/organizations/{self.org.id}/assignments/{assignment_id}/resource/"
        res_download = self.client.get(res_download_url)
        self.assertEqual(res_download.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(res_download.streaming_content), b"%PDF-1.4 sample content")

        # 3. Student Submits Audio + Attachment
        self.client.force_authenticate(user=self.student)
        submit_url = f"/api/assessment/organizations/{self.org.id}/assignments/{assignment_id}/submit/"
        audio_content = b"\x1a\x45\xdf\xa3\x01\x00\x00\x00" + b"\x00" * 64
        audio_file = SimpleUploadedFile("recitation.webm", audio_content, content_type="audio/webm")
        attachment_file = SimpleUploadedFile("notes.txt", b"Student homework notes.", content_type="text/plain")

        submit_res = self.client.post(
            submit_url,
            {
                "audio_recording": audio_file,
                "attachment_file": attachment_file,
                "written_response": "Here is my audio submission.",
            },
            format="multipart",
        )
        self.assertEqual(submit_res.status_code, status.HTTP_201_CREATED)
        submission_id = submit_res.data["id"]
        self.assertIn(f"/api/assessment/organizations/{self.org.id}/submissions/{submission_id}/audio/", submit_res.data["audio_recording"])
        self.assertIn(f"/api/assessment/organizations/{self.org.id}/submissions/{submission_id}/attachment/", submit_res.data["attachment_file"])

        # 4. Student streams own audio and attachment
        audio_stream_url = f"/api/assessment/organizations/{self.org.id}/submissions/{submission_id}/audio/"
        audio_res = self.client.get(audio_stream_url)
        self.assertEqual(audio_res.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(audio_res.streaming_content), audio_content)

        attachment_stream_url = f"/api/assessment/organizations/{self.org.id}/submissions/{submission_id}/attachment/"
        attachment_res = self.client.get(attachment_stream_url)
        self.assertEqual(attachment_res.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(attachment_res.streaming_content), b"Student homework notes.")

        # 5. Teacher and Parent can also access audio and attachment
        self.client.force_authenticate(user=self.teacher)
        self.assertEqual(self.client.get(audio_stream_url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(attachment_stream_url).status_code, status.HTTP_200_OK)

        self.client.force_authenticate(user=self.parent)
        self.assertEqual(self.client.get(audio_stream_url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(attachment_stream_url).status_code, status.HTTP_200_OK)

        # 6. Stranger cannot access audio or attachment
        self.client.force_authenticate(user=self.stranger)
        self.assertEqual(self.client.get(audio_stream_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(attachment_stream_url).status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_cannot_delete_student_assignment_and_teacher_can(self):
        assignment = StudentAssignment.objects.create(
            organization=self.org,
            created_by=self.teacher,
            assigned_student=self.student,
            track=self.track,
            title="Assigned to student",
            max_score=100,
        )

        # Owner cannot delete an assignment given to a student
        self.client.force_authenticate(user=self.owner)
        del_res = self.client.delete(f"/api/assessment/organizations/{self.org.id}/assignments/{assignment.id}/")
        self.assertEqual(del_res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(StudentAssignment.objects.filter(id=assignment.id).exists())

        # Assigned teacher CAN delete the assignment
        self.client.force_authenticate(user=self.teacher)
        del_res_teacher = self.client.delete(f"/api/assessment/organizations/{self.org.id}/assignments/{assignment.id}/")
        self.assertEqual(del_res_teacher.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(StudentAssignment.objects.filter(id=assignment.id).exists())

    def test_owner_cannot_grade_student_submission_when_not_assigned_teacher(self):
        assignment = StudentAssignment.objects.create(
            organization=self.org,
            created_by=self.teacher,
            assigned_student=self.student,
            track=self.track,
            title="Ayatul Kursi Test",
            max_score=100,
        )
        submission = AssignmentSubmission.objects.create(
            assignment=assignment,
            student=self.student,
            written_response="Response text",
            status=SubmissionStatus.SUBMITTED,
        )

        # Owner cannot grade the student since they are not the assigned teacher
        self.client.force_authenticate(user=self.owner)
        grade_url = f"/api/assessment/organizations/{self.org.id}/submissions/{submission.id}/grade/"
        grade_payload = {
            "score": "95.00",
            "teacher_feedback": "Owner grading attempt",
        }
        res = self.client.post(grade_url, grade_payload, format="json")
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("Only the student's assigned teacher can grade", res.data.get("detail", ""))

        # Assigned teacher can grade
        self.client.force_authenticate(user=self.teacher)
        res_teacher = self.client.post(grade_url, grade_payload, format="json")
        self.assertEqual(res_teacher.status_code, status.HTTP_200_OK)
        self.assertEqual(res_teacher.data["status"], SubmissionStatus.GRADED)

    def test_owner_cannot_edit_student_assignment(self):
        assignment = StudentAssignment.objects.create(
            organization=self.org,
            created_by=self.teacher,
            assigned_student=self.student,
            track=self.track,
            title="Original Title",
            max_score=100,
        )

        # Owner cannot edit an assignment given to a student
        self.client.force_authenticate(user=self.owner)
        edit_url = f"/api/assessment/organizations/{self.org.id}/assignments/{assignment.id}/"
        res = self.client.patch(edit_url, {"title": "Hacked Title"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        # Assigned teacher CAN edit
        self.client.force_authenticate(user=self.teacher)
        res_teacher = self.client.patch(edit_url, {"title": "Updated Title"}, format="json")
        self.assertEqual(res_teacher.status_code, status.HTTP_200_OK)
        assignment.refresh_from_db()
        self.assertEqual(assignment.title, "Updated Title")

    def test_teacher_cannot_assign_assignment_to_student_taught_by_another_teacher_in_same_track(self):
        from accounts.models import Role
        from accounts.tests.factories import UserFactory
        from curriculum.models import TeacherTrack
        from organizations.models import OrganizationRole
        from organizations.tests.factories import OrganizationMembershipFactory

        teacher2 = UserFactory(role=Role.SUB, first_name="Other", last_name="Teacher")
        t2_mem = OrganizationMembershipFactory(
            organization=self.org, user=teacher2, role=OrganizationRole.TEACHER
        )
        # teacher2 also teaches self.track in this academy
        TeacherTrack.objects.create(membership=t2_mem, track=self.track, active=True)

        # teacher2 attempts to assign an assignment specifically targeting self.student
        # (who is taught in self.track by self.teacher, not teacher2)
        self.client.force_authenticate(user=teacher2)
        create_url = f"/api/assessment/organizations/{self.org.id}/assignments/"
        payload = {
            "title": "Unauthorized Targeted Homework",
            "track": self.track.id,
            "assigned_student": self.student.id,
            "submission_type": "audio_recitation",
            "max_score": "100.00",
        }
        res = self.client.post(create_url, payload, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        # Must complain that teacher2 does not have an assigned teaching relationship with this student
        error_keys = list(res.data.keys())
        self.assertTrue("assigned_student" in error_keys or "track" in error_keys)

    def test_assignment_deadline_resubmission_and_upload_integrity(self):
        from datetime import timedelta

        past_assignment = StudentAssignment.objects.create(
            organization=self.org,
            track=self.track,
            assigned_student=self.student,
            created_by=self.teacher,
            title="Past Due Homework",
            submission_type=SubmissionType.WRITTEN_TEXT,
            due_date=timezone.now() - timedelta(hours=1),
            max_score=50,
        )
        self.client.force_authenticate(user=self.student)
        late_url = f"/api/assessment/organizations/{self.org.id}/assignments/{past_assignment.id}/submit/"
        res_late = self.client.post(late_url, {"written_response": "Late submission"}, format="json")
        self.assertEqual(res_late.status_code, status.HTTP_400_BAD_REQUEST)

        open_assignment = StudentAssignment.objects.create(
            organization=self.org,
            track=self.track,
            assigned_student=self.student,
            created_by=self.teacher,
            title="Single Submit Homework",
            submission_type=SubmissionType.WRITTEN_TEXT,
            due_date=timezone.now() + timedelta(days=2),
            max_score=50,
        )
        open_url = f"/api/assessment/organizations/{self.org.id}/assignments/{open_assignment.id}/submit/"
        bad_attach = SimpleUploadedFile("payload.html", b"<script>alert(1)</script>", content_type="text/html")
        res_bad_file = self.client.post(
            open_url,
            {"written_response": "With HTML", "attachment_file": bad_attach},
            format="multipart",
        )
        self.assertEqual(res_bad_file.status_code, status.HTTP_400_BAD_REQUEST)

        res_first = self.client.post(open_url, {"written_response": "First try"}, format="json")
        self.assertEqual(res_first.status_code, status.HTTP_201_CREATED)

        res_dup = self.client.post(open_url, {"written_response": "Second try"}, format="json")
        self.assertEqual(res_dup.status_code, status.HTTP_400_BAD_REQUEST)



