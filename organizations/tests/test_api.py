"""API tests for the organization foundation — the tenant boundary, proved.

The authorization half of the SaaS Phase 1 list. This app holds no money and no
recitation recordings yet, but it decides who can reach an academy at all, so the
tests that matter most are the negative ones: an outsider must not read a tenant
by knowing its id, a member of one academy must not touch another's members, a
staff or teacher member must not manage memberships, nobody must be able to create
a second owner, and a suspended member must lose access while keeping their row.

The organization/user data rules are in ``test_models.py``; here the model layer
only appears where a response has to agree with it.
"""

from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Role, User
from accounts.tests.factories import StudentFactory, SubTeacherFactory, UserFactory

from organizations.models import (
    InvitationStatus,
    OrganizationInvitation,
    MembershipStatus,
    Organization,
    OrganizationMembership,
    OrganizationRole,
    active_membership,
)
from organizations.tests.factories import (
    OrganizationMembershipFactory,
    SuspendedMembershipFactory,
    academy,
)

CREATE_URL = reverse("organizations:organization-create")
MINE_URL = reverse("organizations:organization-mine")

NEW_ACADEMY = {
    "name": "Al-Huda Quran Academy",
    "slug": "al-huda-quran-academy",
    "timezone": "Africa/Lagos",
}


def detail_url(organization):
    return reverse("organizations:organization-detail", args=[organization.pk])


def memberships_url(organization):
    return reverse("organizations:membership-list", args=[organization.pk])

def invitations_url(organization):
    return reverse("organizations:invitation-list", args=[organization.pk])

def accept_invitation_url(organization):
    return reverse("organizations:invitation-accept", args=[organization.pk])



def membership_url(membership):
    return reverse(
        "organizations:membership-detail",
        args=[membership.organization_id, membership.pk],
    )


class OrganizationCreationAPITests(APITestCase):
    """POST /api/organizations/ — one request, one tenant, one owner."""

    def setUp(self):
        self.user = StudentFactory()

    def create(self, user=None, **overrides):
        if user is not False:
            self.client.force_authenticate(user=user or self.user)
        return self.client.post(CREATE_URL, {**NEW_ACADEMY, **overrides})

    def test_an_unauthenticated_caller_cannot_create_an_organization(self):
        response = self.client.post(CREATE_URL, NEW_ACADEMY)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(Organization.objects.exists())

    def test_an_authenticated_user_creates_an_organization(self):
        response = self.create()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["slug"], NEW_ACADEMY["slug"])
        self.assertTrue(response.data["is_active"])
        organization = Organization.objects.get(slug=NEW_ACADEMY["slug"])
        self.assertEqual(organization.name, NEW_ACADEMY["name"])

    def test_the_creator_becomes_the_active_owner(self):
        self.create()
        membership = OrganizationMembership.objects.get(user=self.user)
        self.assertEqual(membership.role, OrganizationRole.OWNER)
        self.assertEqual(membership.status, MembershipStatus.ACTIVE)
        self.assertEqual(membership.organization.slug, NEW_ACADEMY["slug"])

    def test_the_creators_account_role_is_unchanged(self):
        self.create()
        self.user.refresh_from_db()
        # A student who founds an academy owns it and is still a student. Phase 1
        # keeps organization authority and account role apart on purpose.
        self.assertEqual(self.user.role, Role.STUDENT)

    def test_a_teacher_creating_an_academy_is_not_made_its_admin(self):
        teacher = SubTeacherFactory()
        self.create(user=teacher)
        teacher.refresh_from_db()
        self.assertEqual(teacher.role, Role.SUB)
        self.assertEqual(
            OrganizationMembership.objects.get(user=teacher).role,
            OrganizationRole.OWNER,
        )

    def test_a_taken_slug_is_refused(self):
        self.create()
        self.client.force_authenticate(user=UserFactory())
        response = self.client.post(CREATE_URL, NEW_ACADEMY)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("slug", response.data)
        self.assertEqual(Organization.objects.count(), 1)

    def test_an_invalid_timezone_is_refused(self):
        response = self.create(timezone="Mars/Olympus")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("timezone", response.data)
        self.assertFalse(Organization.objects.exists())

    def test_a_blank_name_is_refused(self):
        response = self.create(name="")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", response.data)

    def test_the_caller_cannot_ask_to_be_something_other_than_owner(self):
        # Extra fields are ignored rather than honoured: ownership is not an input.
        response = self.create(role="teacher", is_active=False)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(Organization.objects.get(slug=NEW_ACADEMY["slug"]).is_active)
        self.assertEqual(
            OrganizationMembership.objects.get(user=self.user).role,
            OrganizationRole.OWNER,
        )

    def test_a_refused_owner_membership_leaves_no_organization(self):
        with patch.object(
            OrganizationMembership,
            "save",
            side_effect=DjangoValidationError("no membership for you"),
        ):
            response = self.create()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # The whole transaction rolled back: a tenant nobody can administer must
        # not survive its own creation request.
        self.assertFalse(Organization.objects.exists())
        self.assertFalse(OrganizationMembership.objects.exists())

    def test_an_unexpected_failure_also_leaves_no_organization(self):
        # Not a ValidationError, so nothing catches it — the rollback has to come
        # from the transaction rather than from the except clause.
        with patch.object(
            OrganizationMembership, "save", side_effect=RuntimeError("database gone")
        ):
            with self.assertRaises(RuntimeError):
                self.create()
        self.assertFalse(Organization.objects.exists())

    def test_the_new_organization_appears_in_mine_as_owner(self):
        self.create()
        response = self.client.get(MINE_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        entry = response.data[0]
        self.assertEqual(entry["role"], OrganizationRole.OWNER)
        self.assertEqual(entry["status"], MembershipStatus.ACTIVE)
        self.assertEqual(entry["organization"]["slug"], NEW_ACADEMY["slug"])


class TenantWorld(APITestCase):
    """Two independent academies, and every role represented in the first.

    Organization A has an owner, an admin, a staff member, a teacher and a
    suspended teacher. Organization B has its own owner. Nobody belongs to both,
    and ``self.outsider`` belongs to neither — which is what makes every
    cross-tenant assertion below meaningful.
    """

    def setUp(self):
        self.org_a = academy(name="Academy A", slug="academy-a")
        self.owner_a = self.org_a.owner_membership.user
        self.admin_membership_a = OrganizationMembershipFactory(
            organization=self.org_a, role=OrganizationRole.ADMIN
        )
        self.admin_a = self.admin_membership_a.user
        self.staff_membership_a = OrganizationMembershipFactory(
            organization=self.org_a, role=OrganizationRole.STAFF
        )
        self.staff_a = self.staff_membership_a.user
        self.teacher_membership_a = OrganizationMembershipFactory(
            organization=self.org_a, role=OrganizationRole.TEACHER
        )
        self.teacher_a = self.teacher_membership_a.user
        self.suspended_membership_a = SuspendedMembershipFactory(
            organization=self.org_a, role=OrganizationRole.TEACHER
        )
        self.suspended_a = self.suspended_membership_a.user

        self.org_b = academy(name="Academy B", slug="academy-b")
        self.owner_b = self.org_b.owner_membership.user

        self.outsider = UserFactory()

    def as_user(self, user):
        self.client.force_authenticate(user=user)
        return self.client


class OrganizationAccessAPITests(TenantWorld):
    """GET /api/organizations/{id}/ — membership is access; an id is not."""

    def test_every_active_role_can_read_its_own_organization(self):
        for user in (self.owner_a, self.admin_a, self.staff_a, self.teacher_a):
            with self.subTest(user=user.username):
                response = self.as_user(user).get(detail_url(self.org_a))
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["slug"], "academy-a")

    def test_a_member_of_a_cannot_read_b(self):
        response = self.as_user(self.owner_a).get(detail_url(self.org_b))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_member_of_b_cannot_read_a(self):
        response = self.as_user(self.owner_b).get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_each_owner_reads_their_own_organization(self):
        self.assertEqual(
            self.as_user(self.owner_b).get(detail_url(self.org_b)).data["slug"],
            "academy-b",
        )

    def test_an_outsider_cannot_read_an_organization(self):
        response = self.as_user(self.outsider).get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_suspended_member_cannot_read_the_organization(self):
        response = self.as_user(self.suspended_a).get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        # The record stays; only the access is gone.
        self.assertTrue(
            OrganizationMembership.objects.filter(
                pk=self.suspended_membership_a.pk, status=MembershipStatus.SUSPENDED
            ).exists()
        )

    def test_an_unauthenticated_caller_cannot_read_an_organization(self):
        response = self.client.get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


    def test_an_inactive_organization_denies_suspended_member(self):
        self.org_a.is_active = False
        self.org_a.save()
        response = self.as_user(self.suspended_a).get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_an_inactive_organization_cannot_be_read(self):
        self.org_a.is_active = False
        self.org_a.save()
        response = self.as_user(self.owner_a).get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_an_unknown_organization_answers_the_same_as_someone_elses(self):
        # 403 either way, so the response cannot be used to discover which
        # organization ids exist.
        unknown = self.as_user(self.owner_a).get(
            reverse("organizations:organization-detail", args=[999999])
        )
        self.assertEqual(unknown.status_code, status.HTTP_403_FORBIDDEN)


class MyOrganizationsAPITests(TenantWorld):
    """GET /api/organizations/mine/ — the caller's memberships and no one else's."""

    def test_a_member_sees_only_their_own_organization(self):
        response = self.as_user(self.teacher_a).get(MINE_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        entry = response.data[0]
        self.assertEqual(entry["id"], self.teacher_membership_a.pk)
        self.assertEqual(entry["organization"]["slug"], "academy-a")
        self.assertEqual(entry["role"], OrganizationRole.TEACHER)

    def test_a_user_in_two_academies_sees_both_with_the_right_role(self):
        both = OrganizationMembershipFactory(
            organization=self.org_b, user=self.owner_a, role=OrganizationRole.TEACHER
        )
        response = self.as_user(self.owner_a).get(MINE_URL)
        self.assertEqual(len(response.data), 2)
        roles = {
            entry["organization"]["slug"]: entry["role"] for entry in response.data
        }
        self.assertEqual(
            roles, {"academy-a": OrganizationRole.OWNER, "academy-b": both.role}
        )

    def test_an_outsider_belongs_to_nothing(self):
        self.assertEqual(self.as_user(self.outsider).get(MINE_URL).data, [])

    def test_a_suspended_membership_is_not_listed(self):
        self.assertEqual(self.as_user(self.suspended_a).get(MINE_URL).data, [])

    def test_an_inactive_organization_is_not_listed(self):
        self.org_a.is_active = False
        self.org_a.save()
        self.assertEqual(self.as_user(self.teacher_a).get(MINE_URL).data, [])

    def test_an_unauthenticated_caller_gets_nothing(self):
        self.assertEqual(
            self.client.get(MINE_URL).status_code, status.HTTP_401_UNAUTHORIZED
        )


class MembershipListingAPITests(TenantWorld):
    """GET /api/organizations/{id}/memberships/ — the directory is owner/admin only."""

    def test_the_owner_reads_the_membership_list(self):
        response = self.as_user(self.owner_a).get(memberships_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), self.org_a.memberships.count())
        self.assertEqual(response.data[0]["role"], OrganizationRole.OWNER)

    def test_an_admin_reads_the_membership_list(self):
        response = self.as_user(self.admin_a).get(memberships_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        usernames = {entry["username"] for entry in response.data}
        self.assertIn(self.teacher_a.username, usernames)

    def test_a_staff_member_is_refused_the_directory(self):
        response = self.as_user(self.staff_a).get(memberships_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_teacher_is_refused_the_directory(self):
        response = self.as_user(self.teacher_a).get(memberships_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_suspended_admin_is_refused_the_directory(self):
        suspended_admin = SuspendedMembershipFactory(
            organization=self.org_a, role=OrganizationRole.ADMIN
        )
        response = self.as_user(suspended_admin.user).get(memberships_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_another_organizations_owner_is_refused(self):
        response = self.as_user(self.owner_b).get(memberships_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_an_outsider_is_refused(self):
        response = self.as_user(self.outsider).get(memberships_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_an_unauthenticated_caller_is_refused(self):
        self.assertEqual(
            self.client.get(memberships_url(self.org_a)).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_the_listing_contains_only_this_organizations_rows(self):
        response = self.as_user(self.owner_a).get(memberships_url(self.org_a))
        organizations = {entry["organization"] for entry in response.data}
        self.assertEqual(organizations, {self.org_a.pk})
        self.assertNotIn(
            self.owner_b.username, {entry["username"] for entry in response.data}
        )


class InvitationCreationAPITests(TenantWorld):
    def setUp(self):
        super().setUp()
        self.newcomer = UserFactory()

    def add(self, caller, organization=None, **body):
        payload = {"email": getattr(self.newcomer, "email", self.newcomer), "role": "teacher", **body}
        return self.as_user(caller).post(
            invitations_url(organization or self.org_a), payload
        )

    def test_the_owner_adds_a_teacher(self):
        response = self.add(self.owner_a)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["email"], self.newcomer.email)
        self.assertEqual(response.data["status"], "pending")
        invitation = OrganizationInvitation.objects.get(email=self.newcomer.email)
        self.assertEqual(invitation.organization, self.org_a)
        self.assertEqual(invitation.role, "teacher")

    def test_an_admin_adds_a_teacher(self):
        response = self.add(self.admin_a)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_an_admin_may_add_another_admin(self):
        response = self.add(self.admin_a, role="admin")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["role"], "admin")

    def test_a_new_member_can_then_read_the_organization(self):
        # We need to accept the invitation first
        from .factories import OrganizationRole
        from accounts.models import Role
        invitation, token = OrganizationInvitation.generate_token_and_digest()
        import datetime
        from django.utils import timezone
        self.newcomer.role = Role.LEAD
        self.newcomer.save()
        inv_obj = OrganizationInvitation.objects.create(
            organization=self.org_a, email=self.newcomer.email, role="teacher",
            token_digest=token, expires_at=timezone.now() + datetime.timedelta(days=7)
        )
        # Accept it
        self.as_user(self.newcomer).post(accept_invitation_url(self.org_a), {"token": invitation})
        
        response = self.as_user(self.newcomer).get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_a_staff_member_cannot_add_anyone(self):
        response = self.add(self.staff_a)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_teacher_cannot_add_anyone(self):
        response = self.add(self.teacher_a)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_suspended_member_cannot_add_anyone(self):
        self.teacher_membership_a.status = MembershipStatus.SUSPENDED
        self.teacher_membership_a.save()
        response = self.add(self.teacher_a)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_an_outsider_cannot_add_anyone(self):
        outsider = UserFactory()
        response = self.add(outsider)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_another_organizations_owner_cannot_add_to_this_one(self):
        response = self.add(self.owner_b)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_caller_cannot_create_an_owner(self):
        response = self.add(self.owner_a, role="owner")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("role", response.data)

    def test_an_existing_member_cannot_be_invited_again(self):
        self.newcomer = self.teacher_a
        response = self.add(self.owner_a)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_suspended_member_cannot_be_invited_again(self):
        self.teacher_membership_a.status = MembershipStatus.SUSPENDED
        self.teacher_membership_a.save()
        self.newcomer = self.teacher_a
        response = self.add(self.owner_a)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_an_unknown_user_can_be_invited(self):
        payload = {"email": "doesnotexist@example.com", "role": "teacher"}
        response = self.as_user(self.owner_a).post(invitations_url(self.org_a), payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_the_tenant_comes_from_the_url_not_the_body(self):
        payload = {
            "email": self.newcomer.email,
            "role": "teacher",
            "organization": self.org_b.pk,
        }
        response = self.as_user(self.owner_a).post(
            invitations_url(self.org_a), payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            OrganizationInvitation.objects.filter(
                organization=self.org_a, email=self.newcomer.email
            ).exists()
        )
        self.assertFalse(
            OrganizationInvitation.objects.filter(
                organization=self.org_b, email=self.newcomer.email
            ).exists()
        )



class MembershipUpdateAPITests(TenantWorld):
    """PATCH a membership — suspend, reactivate, re-role, and what stays untouchable."""

    def patch_membership(self, caller, membership, **body):
        return self.as_user(caller).patch(membership_url(membership), body)

    def test_the_owner_suspends_a_teacher(self):
        response = self.patch_membership(
            self.owner_a,
            self.teacher_membership_a,
            status=MembershipStatus.SUSPENDED,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], MembershipStatus.SUSPENDED)
        self.teacher_membership_a.refresh_from_db()
        self.assertFalse(self.teacher_membership_a.is_active)

    def test_a_suspended_member_loses_organization_access(self):
        self.patch_membership(
            self.owner_a,
            self.teacher_membership_a,
            status=MembershipStatus.SUSPENDED,
        )
        self.assertEqual(
            self.as_user(self.teacher_a).get(detail_url(self.org_a)).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.as_user(self.teacher_a).get(MINE_URL).data, [])
        # And the row is still there — suspension is not deletion.
        self.assertTrue(
            OrganizationMembership.objects.filter(pk=self.teacher_membership_a.pk).exists()
        )

    def test_the_owner_reactivates_a_suspended_member(self):
        response = self.patch_membership(
            self.owner_a,
            self.suspended_membership_a,
            status=MembershipStatus.ACTIVE,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.as_user(self.suspended_a).get(detail_url(self.org_a)).status_code,
            status.HTTP_200_OK,
        )

    def test_an_admin_suspends_a_teacher(self):
        response = self.patch_membership(
            self.admin_a,
            self.teacher_membership_a,
            status=MembershipStatus.SUSPENDED,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_an_admin_changes_a_members_role(self):
        response = self.patch_membership(
            self.admin_a, self.teacher_membership_a, role=OrganizationRole.STAFF
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.teacher_membership_a.refresh_from_db()
        self.assertEqual(self.teacher_membership_a.role, OrganizationRole.STAFF)

    def test_a_staff_member_cannot_change_a_membership(self):
        response = self.patch_membership(
            self.staff_a, self.teacher_membership_a, role=OrganizationRole.ADMIN
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.teacher_membership_a.refresh_from_db()
        self.assertEqual(self.teacher_membership_a.role, OrganizationRole.TEACHER)

    def test_a_teacher_cannot_change_a_membership(self):
        self.assertEqual(
            self.patch_membership(
                self.teacher_a, self.staff_membership_a, role=OrganizationRole.ADMIN
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_a_member_cannot_promote_themselves(self):
        response = self.patch_membership(
            self.teacher_a, self.teacher_membership_a, role=OrganizationRole.ADMIN
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_an_outsider_cannot_change_a_membership(self):
        self.assertEqual(
            self.patch_membership(
                self.outsider, self.teacher_membership_a, role=OrganizationRole.STAFF
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_another_organizations_owner_cannot_change_this_ones_membership(self):
        self.assertEqual(
            self.patch_membership(
                self.owner_b, self.teacher_membership_a, role=OrganizationRole.STAFF
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_a_membership_of_another_organization_is_not_found_here(self):
        # Addressed through Academy A's URL, which is the only tenant this route
        # can see — so B's membership is a 404, not a 403 that confirms it exists.
        foreign = self.org_b.owner_membership
        response = self.as_user(self.owner_a).patch(
            reverse(
                "organizations:membership-detail", args=[self.org_a.pk, foreign.pk]
            ),
            {"status": MembershipStatus.SUSPENDED},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        foreign.refresh_from_db()
        self.assertTrue(foreign.is_active)

    def test_the_owners_membership_is_not_editable_by_an_admin(self):
        response = self.patch_membership(
            self.admin_a,
            self.org_a.owner_membership,
            status=MembershipStatus.SUSPENDED,
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(self.org_a.owner_membership.is_active)

    def test_the_owners_membership_is_not_editable_by_the_owner_either(self):
        response = self.patch_membership(
            self.owner_a, self.org_a.owner_membership, role=OrganizationRole.ADMIN
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.org_a.owner_membership.role, OrganizationRole.OWNER
        )

    def test_no_one_can_be_promoted_to_owner(self):
        response = self.patch_membership(
            self.owner_a, self.teacher_membership_a, role=OrganizationRole.OWNER
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("role", response.data)
        self.assertEqual(
            self.org_a.memberships.filter(role=OrganizationRole.OWNER).count(), 1
        )

    def test_an_empty_patch_is_refused(self):
        response = self.patch_membership(self.owner_a, self.teacher_membership_a)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_organization_and_user_of_a_membership_are_not_editable(self):
        response = self.patch_membership(
            self.owner_a,
            self.teacher_membership_a,
            organization=self.org_b.pk,
            user=self.outsider.pk,
            status=MembershipStatus.SUSPENDED,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.teacher_membership_a.refresh_from_db()
        self.assertEqual(self.teacher_membership_a.organization, self.org_a)
        self.assertEqual(self.teacher_membership_a.user, self.teacher_a)

    def test_a_whole_object_replace_is_not_offered(self):
        response = self.as_user(self.owner_a).put(
            membership_url(self.teacher_membership_a),
            {"role": OrganizationRole.STAFF},
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_an_unauthenticated_caller_cannot_change_a_membership(self):
        response = self.client.patch(
            membership_url(self.teacher_membership_a),
            {"status": MembershipStatus.SUSPENDED},
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class InvitationLifecycleAPITests(TenantWorld):
    """Real invitation lifecycle tests: pending -> accepted/expired/revoked."""

    def test_new_email_invitation(self):
        """Inviting an email that has no existing user creates pending invitation."""
        response = self.as_user(self.owner_a).post(
            invitations_url(self.org_a),
            {"email": "brandnew@example.com", "role": OrganizationRole.TEACHER},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["email"], "brandnew@example.com")
        self.assertEqual(response.data["status"], InvitationStatus.PENDING)
        inv = OrganizationInvitation.objects.get(email="brandnew@example.com", organization=self.org_a)
        self.assertEqual(inv.role, OrganizationRole.TEACHER)
        self.assertEqual(inv.status, InvitationStatus.PENDING)

    def test_existing_account_invitation(self):
        """Inviting an existing user creates pending invitation without access."""
        user = UserFactory(email="existing@example.com")
        response = self.as_user(self.owner_a).post(
            invitations_url(self.org_a),
            {"email": user.email, "role": OrganizationRole.TEACHER},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(active_membership(user=user, organization=self.org_a))

    def test_duplicate_pending_invitation(self):
        """Cannot create a second pending invitation for the same email."""
        self.as_user(self.owner_a).post(
            invitations_url(self.org_a),
            {"email": "dup@example.com", "role": OrganizationRole.TEACHER},
        )
        second = self.as_user(self.owner_a).post(
            invitations_url(self.org_a),
            {"email": "dup@example.com", "role": OrganizationRole.TEACHER},
        )
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)

    def test_expired_invitation(self):
        """Accepting an expired invitation is rejected."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="expired@example.com")
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() - datetime.timedelta(days=1),
            status=InvitationStatus.PENDING,
        )
        response = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("token", response.data)

    def test_revoked_invitation(self):
        """Accepting a revoked invitation is rejected."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="revoked@example.com")
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.REVOKED,
        )
        response = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_token(self):
        """Accepting with invalid token is rejected."""
        user = UserFactory(email="valid@example.com")
        response = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": "completely-bogus-token"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_wrong_email(self):
        """Accepting an invitation from a different account is rejected."""
        import datetime
        from django.utils import timezone

        invited_email = "target@example.com"
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=invited_email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )
        imposter = UserFactory(email="imposter@example.com")
        response = self.as_user(imposter).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_accepted_invitation(self):
        """Accepting valid invitation creates active membership atomically."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="accepted@example.com", role=Role.LEAD)
        token, digest = OrganizationInvitation.generate_token_and_digest()
        inv = OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )
        response = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvitationStatus.ACCEPTED)
        self.assertIsNotNone(inv.accepted_at)
        membership = active_membership(user=user, organization=self.org_a)
        self.assertIsNotNone(membership)
        self.assertEqual(membership.role, OrganizationRole.TEACHER)

    def test_second_acceptance(self):
        """Cannot accept an already accepted invitation."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="once@example.com", role=Role.LEAD)
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )
        first = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(first.status_code, status.HTTP_200_OK)

        # Second attempt
        second = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)

    def test_existing_membership_edge_case(self):
        """If user is already a member, acceptance is rejected with clear error."""
        import datetime
        from django.utils import timezone

        # teacher_a is already a member of org_a
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=self.teacher_a.email,
            role=OrganizationRole.ADMIN,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )
        response = self.as_user(self.teacher_a).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already a member", str(response.data))

    def test_invited_teacher_has_no_membership_before_acceptance(self):
        """An invited teacher cannot access academy before accepting."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="notyet@example.com")
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )
        self.assertIsNone(active_membership(user=user, organization=self.org_a))
        response = self.as_user(user).get(detail_url(self.org_a))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_accepted_teacher_gets_membership_only_after_acceptance(self):
        """An invited teacher gains access only after accepting."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="nowmember@example.com", role=Role.LEAD)
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )
        # Before
        self.assertEqual(
            self.as_user(user).get(detail_url(self.org_a)).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        # Accept
        accept_res = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(accept_res.status_code, status.HTTP_200_OK)
        # After
        self.assertEqual(
            self.as_user(user).get(detail_url(self.org_a)).status_code,
            status.HTTP_200_OK,
        )

    def test_cross_organization_invitation_token_rejected(self):
        """Token from academy A cannot be accepted against academy B."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="crossorg@example.com", role=Role.LEAD)
        token, digest = OrganizationInvitation.generate_token_and_digest()
        OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )
        # Attempt to accept against org_b
        response = self.as_user(user).post(
            accept_invitation_url(self.org_b), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_existing_suspended_membership_rejected_and_not_reactivated(self):
        """Accepting an invitation when member is suspended must be rejected, role & status preserved."""
        import datetime
        from django.utils import timezone

        user = self.suspended_a
        original_role = self.suspended_membership_a.role
        original_status = self.suspended_membership_a.status
        self.assertEqual(original_status, MembershipStatus.SUSPENDED)

        token, digest = OrganizationInvitation.generate_token_and_digest()
        invitation = OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.ADMIN,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )

        response = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already a member", str(response.data))

        # Check membership status and role untouched
        self.suspended_membership_a.refresh_from_db()
        self.assertEqual(self.suspended_membership_a.status, original_status)
        self.assertEqual(self.suspended_membership_a.role, original_role)

        # Check invitation remains pending
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, InvitationStatus.PENDING)
        self.assertIsNone(invitation.accepted_at)

    def test_existing_active_membership_rejected_role_unchanged_invitation_pending(self):
        """Accepting an invitation when member is active must be rejected, role unchanged, invitation pending."""
        import datetime
        from django.utils import timezone

        user = self.teacher_a
        original_role = self.teacher_membership_a.role
        self.assertEqual(original_role, OrganizationRole.TEACHER)

        token, digest = OrganizationInvitation.generate_token_and_digest()
        invitation = OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.ADMIN,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )

        response = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Role remains unchanged
        self.teacher_membership_a.refresh_from_db()
        self.assertEqual(self.teacher_membership_a.role, original_role)

        # Invitation remains pending
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, InvitationStatus.PENDING)
        self.assertIsNone(invitation.accepted_at)

    def test_owner_cannot_be_created_through_an_invitation(self):
        """An invitation with owner role cannot be accepted."""
        import datetime
        from django.utils import timezone

        user = UserFactory(email="ownerinv@example.com")
        token, digest = OrganizationInvitation.generate_token_and_digest()
        invitation = OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.OWNER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )

        response = self.as_user(user).post(
            accept_invitation_url(self.org_a), {"token": token}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Owner cannot be created", str(response.data))

        # No membership created
        self.assertFalse(
            OrganizationMembership.objects.filter(
                organization=self.org_a, user=user
            ).exists()
        )
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, InvitationStatus.PENDING)

    def test_invitation_acceptance_atomicity_rollback(self):
        """If transaction fails during acceptance, rollback leaves invitation pending and no membership."""
        import datetime
        from django.utils import timezone
        from unittest.mock import patch

        from accounts.models import Role
        user = UserFactory(email="rollback@example.com", role=Role.LEAD)
        token, digest = OrganizationInvitation.generate_token_and_digest()
        invitation = OrganizationInvitation.objects.create(
            organization=self.org_a,
            email=user.email,
            role=OrganizationRole.TEACHER,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )

        # Simulate exception during invitation.save update_fields
        with patch.object(OrganizationInvitation, "save", side_effect=RuntimeError("Database explosion")):
            with self.assertRaises(RuntimeError):
                self.as_user(user).post(
                    accept_invitation_url(self.org_a), {"token": token}
                )

        # Verify rollback: no membership created
        self.assertFalse(
            OrganizationMembership.objects.filter(
                organization=self.org_a, user=user
            ).exists()
        )
        # Verify invitation remains pending
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, InvitationStatus.PENDING)
        self.assertIsNone(invitation.accepted_at)


class OrganizationBrandingAPITests(TenantWorld):
    """GET/POST/DELETE /api/organizations/{id}/branding/ — database-backed branding."""

    def branding_url(self, organization):
        return reverse("organizations:organization-branding", args=[organization.pk])

    def test_owner_can_save_and_reset_academy_branding(self):
        post_resp = self.as_user(self.owner_a).post(
            self.branding_url(self.org_a),
            {
                "primaryColor": "#059669",
                "logoUrl": "https://cdn.iqralms.com/logo.png",
            },
            format="json",
        )
        self.assertEqual(post_resp.status_code, status.HTTP_200_OK)
        self.org_a.refresh_from_db()
        self.assertEqual(self.org_a.primary_color, "#059669")
        self.assertEqual(self.org_a.logo_url, "https://cdn.iqralms.com/logo.png")

        # Teacher in the same academy can read the branding
        get_resp = self.as_user(self.teacher_a).get(self.branding_url(self.org_a))
        self.assertEqual(get_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(get_resp.data["branding"]["primaryColor"], "#059669")
        self.assertEqual(
            get_resp.data["branding"]["logoUrl"],
            "https://cdn.iqralms.com/logo.png",
        )

        # Owner resets branding
        del_resp = self.as_user(self.owner_a).delete(self.branding_url(self.org_a))
        self.assertEqual(del_resp.status_code, status.HTTP_200_OK)
        self.org_a.refresh_from_db()
        self.assertEqual(self.org_a.logo_url, "")
        self.assertEqual(self.org_a.primary_color, "#044b36")

    def test_teacher_cannot_modify_academy_branding(self):
        resp = self.as_user(self.teacher_a).post(
            self.branding_url(self.org_a),
            {"primaryColor": "#b91c1c"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_branding_rejects_svg_and_non_string_and_records_audit_log(self):
        from audit_logs.models import AuditAction, AuditLog

        bad_resp = self.as_user(self.owner_a).post(
            self.branding_url(self.org_a),
            {"logoUrl": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="},
            format="json",
        )
        self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST)

        non_str_resp = self.as_user(self.owner_a).post(
            self.branding_url(self.org_a),
            {"logoUrl": ["not-a-string"]},
            format="json",
        )
        self.assertEqual(non_str_resp.status_code, status.HTTP_400_BAD_REQUEST)

        ok_resp = self.as_user(self.owner_a).post(
            self.branding_url(self.org_a),
            {"primaryColor": "#112233"},
            format="json",
        )
        self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(
            AuditLog.objects.filter(
                organization=self.org_a,
                action=AuditAction.ORGANIZATION_SETTINGS_UPDATED,
            ).exists()
        )


class OrganizationNameProtectionAndRequestAPITests(TenantWorld):
    """Academy names & slugs are locked from unilateral edits; renames require creator approval."""

    def name_requests_url(self, organization):
        return reverse("organizations:name-change-request-list", args=[organization.pk])

    def test_owner_cannot_change_academy_name_directly_via_patch(self):
        original_name = self.org_a.name
        resp = self.as_user(self.owner_a).patch(
            detail_url(self.org_a),
            {"name": "Renamed Without Permission"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("creator approval", str(resp.data).lower())
        self.org_a.refresh_from_db()
        self.assertEqual(self.org_a.name, original_name)

    def test_admin_cannot_change_academy_name_or_slug_directly_via_patch_or_put(self):
        original_name = self.org_a.name
        original_slug = self.org_a.slug

        patch_name = self.as_user(self.admin_a).patch(
            detail_url(self.org_a),
            {"name": "Sneaky Rename"},
            format="json",
        )
        self.assertEqual(patch_name.status_code, status.HTTP_403_FORBIDDEN)

        patch_slug = self.as_user(self.admin_a).patch(
            detail_url(self.org_a),
            {"slug": "sneaky-slug"},
            format="json",
        )
        self.assertEqual(patch_slug.status_code, status.HTTP_403_FORBIDDEN)

        put_name = self.as_user(self.admin_a).put(
            detail_url(self.org_a),
            {
                "name": "Put Rename",
                "slug": original_slug,
                "timezone": self.org_a.timezone,
            },
            format="json",
        )
        self.assertEqual(put_name.status_code, status.HTTP_403_FORBIDDEN)

        self.org_a.refresh_from_db()
        self.assertEqual(self.org_a.name, original_name)
        self.assertEqual(self.org_a.slug, original_slug)

    def test_owner_can_still_update_timezone_and_currency_without_changing_name(self):
        resp = self.as_user(self.owner_a).patch(
            detail_url(self.org_a),
            {"timezone": "Europe/London", "currency": "GBP"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.org_a.refresh_from_db()
        self.assertEqual(self.org_a.timezone, "Europe/London")
        self.assertEqual(self.org_a.currency, "GBP")
        self.assertEqual(self.org_a.name, "Academy A")

    def test_owner_can_submit_and_list_name_change_requests_and_duplicates_are_blocked(self):
        from audit_logs.models import AuditAction, AuditLog
        from organizations.models import NameChangeRequestStatus, OrganizationNameChangeRequest

        # Same name rejected
        same_resp = self.as_user(self.owner_a).post(
            self.name_requests_url(self.org_a),
            {"requested_name": "Academy A", "reason": "No change"},
            format="json",
        )
        self.assertEqual(same_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid request succeeds
        create_resp = self.as_user(self.owner_a).post(
            self.name_requests_url(self.org_a),
            {
                "requested_name": "Al-Fajr Quran Institute",
                "reason": "Official legal rebrand registered with charity commission.",
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(create_resp.data["current_name"], "Academy A")
        self.assertEqual(create_resp.data["requested_name"], "Al-Fajr Quran Institute")
        self.assertEqual(create_resp.data["status"], NameChangeRequestStatus.PENDING)

        # Academy name itself has NOT changed yet
        self.org_a.refresh_from_db()
        self.assertEqual(self.org_a.name, "Academy A")

        # Audit log recorded
        self.assertTrue(
            AuditLog.objects.filter(
                organization=self.org_a,
                action=AuditAction.ORGANIZATION_NAME_CHANGE_REQUESTED,
            ).exists()
        )

        # Duplicate pending request blocked
        dup_resp = self.as_user(self.admin_a).post(
            self.name_requests_url(self.org_a),
            {"requested_name": "Another Name", "reason": "Duplicate"},
            format="json",
        )
        self.assertEqual(dup_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            OrganizationNameChangeRequest.objects.filter(organization=self.org_a).count(),
            1,
        )

        # Owner can list their academy's requests
        list_resp = self.as_user(self.owner_a).get(self.name_requests_url(self.org_a))
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_resp.data), 1)
        self.assertEqual(list_resp.data[0]["requested_name"], "Al-Fajr Quran Institute")

    def test_teacher_outsider_and_other_tenant_owner_cannot_access_name_change_requests(self):
        for user in (self.teacher_a, self.staff_a, self.outsider, self.owner_b):
            with self.subTest(user=user.username):
                get_resp = self.as_user(user).get(self.name_requests_url(self.org_a))
                self.assertEqual(get_resp.status_code, status.HTTP_403_FORBIDDEN)
                post_resp = self.as_user(user).post(
                    self.name_requests_url(self.org_a),
                    {"requested_name": "Unauthorized Name", "reason": "Test"},
                    format="json",
                )
                self.assertEqual(post_resp.status_code, status.HTTP_403_FORBIDDEN)

