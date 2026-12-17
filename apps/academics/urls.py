# apps/academics/urls.py
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .live_term_registration_views import LiveTermRegistrationRosterView, LiveTermRegistrationDetailView
from .term_curriculum_views import TermCurriculumDraftView
from .term_curriculum_catalogue_views import CurriculumNavigationView, TermCurriculumCatalogueView
from .term_registration_views import TermRegistrationPreparationView, TermRegistrationActivationView
from .views import (
    SchoolSettingsView,
    AcademicSessionViewSet,
    AcademicTermViewSet,
    ClassViewSet,
    ClassArmViewSet,
    SubjectViewSet,
    ClassSubjectViewSet
)


router = DefaultRouter()
router.register(r'sessions', AcademicSessionViewSet, basename='academic-session')
router.register(r'terms', AcademicTermViewSet, basename='academic-term')
router.register(r'classes', ClassViewSet, basename='class')
router.register(r'class-arms', ClassArmViewSet, basename='class-arm')
router.register(r'subjects', SubjectViewSet, basename='subject')
router.register(r'class-subjects', ClassSubjectViewSet, basename='class-subject')

app_name = 'academics'

urlpatterns = [
    path('settings/', SchoolSettingsView.as_view(), name='school-settings'),
    path('curriculum-navigation/', CurriculumNavigationView.as_view(), name='curriculum-navigation'),
    path('term-subject-list/', TermCurriculumCatalogueView.as_view(), name='term-subject-list'),
    path('term-curriculum-draft/', TermCurriculumDraftView.as_view(), name='term-curriculum-draft'),
    path('live-term-registrations/', LiveTermRegistrationRosterView.as_view(), name='live-term-registration-roster'),
    path('live-term-registrations/<uuid:enrollment_id>/', LiveTermRegistrationDetailView.as_view(), name='live-term-registration-detail'),
    path('term-registration-preparation/', TermRegistrationPreparationView.as_view(), name='term-registration-preparation'),
    path('term-registration-activation/', TermRegistrationActivationView.as_view(), name='term-registration-activation'),
    path('', include(router.urls)),
]