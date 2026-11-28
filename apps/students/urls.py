from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import StudentViewSet, StudentDocumentViewSet, StudentGuardianViewSet, StudentEnrollmentViewSet

router = DefaultRouter()
# Register the static documents route before the empty-prefix student route.
# Otherwise the student detail route can consume "documents" as a student PK.
router.register(r'documents', StudentDocumentViewSet, basename='student-document')
router.register(r'guardians', StudentGuardianViewSet, basename='student-guardian')
router.register(r'enrollments', StudentEnrollmentViewSet, basename='student-enrollment')
router.register(r'', StudentViewSet, basename='student')

app_name = 'students'

urlpatterns = [
    path('', include(router.urls)),
]