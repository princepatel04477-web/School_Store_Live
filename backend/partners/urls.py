from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    CommissionRuleViewSet,
    OrderRefundView,
    PartnerAdminGrantView,
    PartnerAccountViewSet,
    PartnerAnalyticsView,
    PartnerChangePasswordView,
    PartnerDashboardView,
    PartnerMyCommissionView,
    PartnerProfileView,
    PartnerReportDownloadView,
    SettlementViewSet,
)

router = DefaultRouter()
router.register("accounts", PartnerAccountViewSet, basename="partner-account")
router.register("commission-rules", CommissionRuleViewSet, basename="commission-rule")
router.register("settlements", SettlementViewSet, basename="settlement")

urlpatterns = [
    path("change-password/", PartnerChangePasswordView.as_view(), name="partner-change-password"),
    path("dashboard/", PartnerDashboardView.as_view(), name="partner-dashboard"),
    path("analytics/", PartnerAnalyticsView.as_view(), name="partner-analytics"),
    path("my-commission/", PartnerMyCommissionView.as_view(), name="partner-my-commission"),
    path("profile/", PartnerProfileView.as_view(), name="partner-profile"),
    path("admin-grants/", PartnerAdminGrantView.as_view(), name="partner-admin-grants"),
    path("refunds/", OrderRefundView.as_view(), name="partner-order-refund"),
    path("reports/download/", PartnerReportDownloadView.as_view(), name="partner-report-download"),
    path("", include(router.urls)),
]
