# apps/dashboard/urls.py
from django.urls import path
from .views import (
    AdminDashboardAPIView,
    StaffDashboardAPIView,
    StaffClassStudentsAPIView,
    StudentDashboardAPIView,
    ParentDashboardAPIView,
    AcademicOverviewAPIView,
    EnrollmentAnalyticsAPIView,
    StaffAnalyticsAPIView,
)

from .result_analytics_views import ResultAnalyticsAPIView, ResultAnalyticsReportAPIView

app_name = 'dashboard'

urlpatterns = [
    # Role-Specific Portal Dashboards
    path('admin/', AdminDashboardAPIView.as_view(), name='dashboard-admin'),
    path('staff/', StaffDashboardAPIView.as_view(), name='dashboard-staff'),
    path('staff/class-students/', StaffClassStudentsAPIView.as_view(), name='dashboard-staff-class-students'),
    path('student/', StudentDashboardAPIView.as_view(), name='dashboard-student'),
    path('parent/', ParentDashboardAPIView.as_view(), name='dashboard-parent'),

    # Academic Overview (Role-Scoped)
    path('academic-overview/', AcademicOverviewAPIView.as_view(), name='dashboard-academic-overview'),

    # Administrator Deep Analytics
    path('analytics/enrollments/', EnrollmentAnalyticsAPIView.as_view(), name='dashboard-analytics-enrollments'),
    path('analytics/staff/', StaffAnalyticsAPIView.as_view(), name='dashboard-analytics-staff'),
    path('analytics/results/', ResultAnalyticsAPIView.as_view(), name='dashboard-analytics-results'),
    path('analytics/results/report/', ResultAnalyticsReportAPIView.as_view(), name='dashboard-analytics-results-report'),
]