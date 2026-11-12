from django.test import TestCase

from accounts.models import Role, User, ParentLink
from accounts.tests.factories import UserFactory
from organizations.models import OrganizationRole, MembershipStatus, OrganizationMembership
from organizations.tests.factories import academy
from imports.models import ImportJob, ImportKind, ImportStatus
from imports.services import ImportValidator, commit_import

class ImportServicesTests(TestCase):
    def setUp(self):
        self.owner = UserFactory()
        self.org = academy(owner=self.owner)
        self.job = ImportJob.objects.create(
            organization=self.org,
            created_by=self.owner,
            kind=ImportKind.STUDENTS,
            status=ImportStatus.UPLOADED,
            file_name="students.csv",
            file_size=100,
            file_type="text/csv",
            column_mapping={
                "email": "email",
                "first_name": "first_name",
                "last_name": "last_name",
                "timezone": "timezone",
                "parent_email": "parent_email"
            }
        )
        
    def test_idempotency(self):
        rows = [
            {"email": "student@example.com", "first_name": "S", "last_name": "S", "timezone": "UTC"}
        ]
        
        validator = ImportValidator(self.job, rows)
        validator.validate()
        
        self.assertEqual(self.job.valid_row_count, 1)
        commit_import(self.job)
        
        self.assertEqual(User.objects.filter(email="student@example.com").count(), 1)
        
        # Run again with same data
        job2 = ImportJob.objects.create(
            organization=self.org,
            created_by=self.owner,
            kind=ImportKind.STUDENTS,
            status=ImportStatus.UPLOADED,
            file_name="students.csv",
            file_size=100,
            file_type="text/csv",
            column_mapping={
                "email": "email",
                "first_name": "first_name",
                "last_name": "last_name",
                "timezone": "timezone",
                "parent_email": "parent_email"
            }
        )
        validator2 = ImportValidator(job2, rows)
        validator2.validate()
        
        self.assertEqual(job2.valid_row_count, 1)
        commit_import(job2)
        
        # User count should still be 1
        self.assertEqual(User.objects.filter(email="student@example.com").count(), 1)
        self.assertEqual(job2.updated_count, 1)
        self.assertEqual(job2.created_count, 0)
        
        # Memberships should still be 1
        u = User.objects.get(email="student@example.com")
        self.assertEqual(OrganizationMembership.objects.filter(user=u, organization=self.org).count(), 1)

    def test_parent_child_link(self):
        # Create a parent
        parent = UserFactory(email="parent@example.com", role=Role.PARENT)
        OrganizationMembership.objects.create(user=parent, organization=self.org, role=OrganizationRole.PARENT)
        
        rows = [
            {
                "email": "student_linked@example.com", 
                "first_name": "S", 
                "last_name": "S", 
                "timezone": "UTC",
                "parent_email": "parent@example.com"
            }
        ]
        
        validator = ImportValidator(self.job, rows)
        validator.validate()
        
        self.assertEqual(len(self.job.error_report), 0)
        self.assertEqual(self.job.valid_row_count, 1)
        
        commit_import(self.job)
        
        child = User.objects.get(email="student_linked@example.com")
        self.assertTrue(ParentLink.objects.filter(parent=parent, student=child).exists())
        
    def test_parent_child_link_fails_if_parent_missing(self):
        rows = [
            {
                "email": "student_unlinked@example.com", 
                "first_name": "S", 
                "last_name": "S", 
                "timezone": "UTC",
                "parent_email": "nonexistent@example.com"
            }
        ]
        
        validator = ImportValidator(self.job, rows)
        validator.validate()
        
        self.assertEqual(self.job.valid_row_count, 0)
        self.assertEqual(len(self.job.error_report), 1)
        self.assertEqual(self.job.error_report[0]["code"], "invalid_reference")

    def test_csv_import_student_cap_enforcement(self):
        from billing.models import PlatformSubscription, SubscriptionStatus

        # Organization is on Starter tier (cap 25)
        PlatformSubscription.objects.create(
            organization=self.org,
            tier="starter",
            paystack_plan_code="PLN_starter",
            status=SubscriptionStatus.ACTIVE,
        )

        # Pre-populate 24 active students
        for i in range(24):
            u = UserFactory(role=Role.STUDENT)
            OrganizationMembership.objects.create(
                organization=self.org,
                user=u,
                role=OrganizationRole.STUDENT,
                status=MembershipStatus.ACTIVE,
            )

        # Import 3 students: 1st should pass (25th), 2nd and 3rd should fail
        rows = [
            {"email": "stud_batch_1@example.com", "first_name": "One", "last_name": "S", "timezone": "UTC"},
            {"email": "stud_batch_2@example.com", "first_name": "Two", "last_name": "S", "timezone": "UTC"},
            {"email": "stud_batch_3@example.com", "first_name": "Three", "last_name": "S", "timezone": "UTC"},
        ]

        validator = ImportValidator(self.job, rows)
        validator.validate()

        self.assertEqual(self.job.valid_row_count, 1)
        self.assertEqual(self.job.invalid_row_count, 2)
        self.assertEqual(len(self.job.error_report), 2)
        for err in self.job.error_report:
            self.assertEqual(err["code"], "limit_reached")
            self.assertIn("This academy has reached its student limit for the Starter plan.", err["message"])

        commit_import(self.job)
        self.assertEqual(
            OrganizationMembership.objects.filter(
                organization=self.org, role=OrganizationRole.STUDENT, status=MembershipStatus.ACTIVE
            ).count(),
            25,
        )

    def test_case_insensitive_existing_user_reuse_on_commit(self):
        existing = UserFactory(email="MixedCase@Example.com", role=Role.STUDENT)
        job = ImportJob.objects.create(
            organization=self.org,
            created_by=self.owner,
            kind=ImportKind.STUDENTS,
            file_name="case.csv",
            file_size=50,
            file_type="text/csv",
            column_mapping={
                "email": "email",
                "first_name": "first_name",
                "last_name": "last_name",
                "timezone": "timezone",
            },
        )
        rows = [
            {
                "email": "mixedcase@example.com",
                "first_name": "Mixed",
                "last_name": "Case",
                "timezone": "UTC",
            }
        ]
        validator = ImportValidator(job, rows)
        validator.validate()
        self.assertEqual(job.valid_row_count, 1)

        commit_import(job)
        self.assertEqual(job.updated_count, 1)
        self.assertEqual(job.created_count, 0)
        self.assertTrue(
            OrganizationMembership.objects.filter(
                organization=self.org, user=existing, role=OrganizationRole.STUDENT
            ).exists()
        )

