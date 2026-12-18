from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import StudentViewSet, StudentDocumentViewSet, StudentGuardianViewSet, StudentEnrollmentViewSet
from .export_views import StudentEnrolmentExportView, StudentRecordsExportView
from .promotion_views import (
    StudentPromotionJobListCreateView, StudentPromotionJobStatusView,
    StudentPromotionJobProcessNextView,
)
from .enrollment_erasure_views import (
    StudentEnrollmentErasureJobsView, StudentEnrollmentErasureJobStatusView,
    StudentEnrollmentErasureJobProcessNextView,
)
from .import_views import (
    StudentImportTemplateView, EnrolmentImportTemplateView,
    StudentMasterImportPreviewView, StudentMasterImportCommitView,
    EnrolmentImportPreviewView, EnrolmentImportCommitView,
    StudentImportBatchListView, StudentImportBatchStatusView, StudentMasterImportProcessChunkView,
    EnrolmentImportProcessChunkView, StudentImportCredentialsExportView,
)

router = DefaultRouter()
router.register(r'documents', StudentDocumentViewSet, basename='student-document')
router.register(r'guardians', StudentGuardianViewSet, basename='student-guardian')
router.register(r'enrollments', StudentEnrollmentViewSet, basename='student-enrollment')
router.register(r'', StudentViewSet, basename='student')

app_name = 'students'

urlpatterns = [
    path("export/enrolments/", StudentEnrolmentExportView.as_view(), name="student-enrolment-export"),
    path("export/student-records/", StudentRecordsExportView.as_view(), name="student-records-export"),
    path('<uuid:student_id>/enrollment-erasure-jobs/', StudentEnrollmentErasureJobsView.as_view(), name='student-enrollment-erasure-jobs'),
    path('enrollment-erasure-jobs/<uuid:job_id>/', StudentEnrollmentErasureJobStatusView.as_view(), name='student-enrollment-erasure-job-status'),
    path('enrollment-erasure-jobs/<uuid:job_id>/process-next/', StudentEnrollmentErasureJobProcessNextView.as_view(), name='student-enrollment-erasure-job-process-next'),
    path('promotion-jobs/', StudentPromotionJobListCreateView.as_view(), name='student-promotion-jobs'),
    path('promotion-jobs/<uuid:job_id>/', StudentPromotionJobStatusView.as_view(), name='student-promotion-job-status'),
    path('promotion-jobs/<uuid:job_id>/process-next/', StudentPromotionJobProcessNextView.as_view(), name='student-promotion-job-process-next'),
    path('import/student-template/', StudentImportTemplateView.as_view(), name='student-import-template'),
    path('import/enrolment-template/', EnrolmentImportTemplateView.as_view(), name='enrolment-import-template'),
    path('import/student-preview/', StudentMasterImportPreviewView.as_view(), name='student-import-preview'),
    path('import/student-commit/', StudentMasterImportCommitView.as_view(), name='student-import-commit'),
    path('import/enrolment-preview/', EnrolmentImportPreviewView.as_view(), name='enrolment-import-preview'),
    path('import/enrolment-commit/', EnrolmentImportCommitView.as_view(), name='enrolment-import-commit'),
    path('import/batches/<uuid:batch_id>/enrolment-process-next/', EnrolmentImportProcessChunkView.as_view(), name='enrolment-import-process-next'),
    path('import/batches/<uuid:batch_id>/student-export/', StudentImportCredentialsExportView.as_view(), name='student-import-export'),
    path('import/batches/', StudentImportBatchListView.as_view(), name='student-import-batches'),
    path('import/batches/<uuid:batch_id>/status/', StudentImportBatchStatusView.as_view(), name='student-import-batch-status'),
    path('import/batches/<uuid:batch_id>/process-next/', StudentMasterImportProcessChunkView.as_view(), name='student-import-process-next'),
    path('', include(router.urls)),
]
