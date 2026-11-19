"""URL routing for Platform Creator / Super Admin Command Center."""

from django.urls import path
from .platform_admin_views import (
    PlatformAdminOverviewView,
    PlatformAdminSubscribersView,
    PlatformAdminSubscriberDetailView,
    PlatformAdminSubscriberManageView,
    PlatformAdminNameChangeRequestListView,
    PlatformAdminNameChangeRequestReviewView,
    PlatformAdminUsersView,
    PlatformAdminMoneyView,
    PlatformAdminSystemLogsView,
    PlatformAdminActivitiesView,
    PlatformAdminOnboardingVideosView,
    PlatformAdminSendOnboardingEmailView,
    PlatformAdminDispatchesView,
    PlatformAdminAnnouncementsView,
    PlatformAdminVideoProviderView,
    PlatformContactInquiryView,
)

urlpatterns = [
    path("overview/", PlatformAdminOverviewView.as_view(), name="platform_admin_overview"),
    path("video-provider/", PlatformAdminVideoProviderView.as_view(), name="platform_admin_video_provider"),
    path("subscribers/", PlatformAdminSubscribersView.as_view(), name="platform_admin_subscribers"),
    path("subscribers/<int:pk>/", PlatformAdminSubscriberDetailView.as_view(), name="platform_admin_subscriber_detail"),
    path("subscribers/<int:pk>/manage/", PlatformAdminSubscriberManageView.as_view(), name="platform_admin_subscriber_manage"),
    path("name-change-requests/", PlatformAdminNameChangeRequestListView.as_view(), name="platform_admin_name_change_requests"),
    path("name-change-requests/<int:pk>/review/", PlatformAdminNameChangeRequestReviewView.as_view(), name="platform_admin_name_change_request_review"),
    path("users/", PlatformAdminUsersView.as_view(), name="platform_admin_users"),
    path("money/", PlatformAdminMoneyView.as_view(), name="platform_admin_money"),
    path("system-logs/", PlatformAdminSystemLogsView.as_view(), name="platform_admin_system_logs"),
    path("activities/", PlatformAdminActivitiesView.as_view(), name="platform_admin_activities"),
    path("onboarding-videos/", PlatformAdminOnboardingVideosView.as_view(), name="platform_admin_onboarding_videos"),
    path("send-onboarding-email/", PlatformAdminSendOnboardingEmailView.as_view(), name="platform_admin_send_onboarding_email"),
    path("onboarding-dispatches/", PlatformAdminDispatchesView.as_view(), name="platform_admin_onboarding_dispatches"),
    path("announcements/", PlatformAdminAnnouncementsView.as_view(), name="platform_admin_announcements"),
    path("contact/", PlatformContactInquiryView.as_view(), name="platform_contact_inquiry"),
]
