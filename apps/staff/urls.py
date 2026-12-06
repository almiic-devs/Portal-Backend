from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    DepartmentViewSet,
    DesignationViewSet,
    StaffViewSet,
    StaffEmploymentViewSet,
    StaffQualificationViewSet,
    StaffDocumentViewSet,
    TeacherAssignmentViewSet
)

router = DefaultRouter()
router.register(r'departments', DepartmentViewSet, basename='department')
router.register(r'designations', DesignationViewSet, basename='designation')
router.register(r'employment', StaffEmploymentViewSet, basename='staff-employment')
router.register(r'qualifications', StaffQualificationViewSet, basename='staff-qualification')
router.register(r'documents', StaffDocumentViewSet, basename='staff-document')
router.register(r'assignments', TeacherAssignmentViewSet, basename='teacher-assignment')
router.register(r'', StaffViewSet, basename='staff')

app_name = 'staff'

urlpatterns = [
    # Explicit class-teacher route. Keep this before the router include so the
    # static path is resolved before any generic assignment detail route.
    path(
        'assignments/class-teachers/',
        TeacherAssignmentViewSet.as_view({'get': 'class_teachers'}),
        name='class-teacher-assignments',
    ),
    path('', include(router.urls)),
]