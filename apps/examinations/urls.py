from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    ExaminationViewSet,
    AssessmentComponentViewSet,
    GradingScaleViewSet,
    PassMarkConfigurationViewSet,
    StudentScoreViewSet,
    ScoreCorrectionRequestViewSet,
    StudentResultViewSet,
    StudentTermSummaryViewSet,
    ResultWorkflowAuditViewSet,
    ResultPublicationHoldViewSet,
)
from .monitoring_views import ScoreSubmissionMonitorView
from .public_verification_views import PublicReportCardVerificationView
from .subject_performance_views import SubjectPerformanceAnalyticsView
from .historical_results_views import HistoricalResultsImportJobsView, HistoricalResultsImportJobStatusView, HistoricalResultsImportJobProcessNextView, StudentHistoricalResultsView, HistoricalResultPublicVerificationView, HistoricalResultDownloadView, MyHistoricalResultsView
from .views import ResultProcessingJobStartView, ResultProcessingJobStatusView, ResultProcessingJobNextBatchView, ResultProcessingJobCancelView

router = DefaultRouter()
router.register(r'exams', ExaminationViewSet, basename='examination')
router.register(r'components', AssessmentComponentViewSet, basename='assessment-component')
router.register(r'grading-scales', GradingScaleViewSet, basename='grading-scale')
router.register(r'pass-marks', PassMarkConfigurationViewSet, basename='pass-mark-configuration')
router.register(r'scores', StudentScoreViewSet, basename='student-score')
router.register(r'score-corrections', ScoreCorrectionRequestViewSet, basename='score-correction-request')
router.register(r'subject-results', StudentResultViewSet, basename='student-result')
router.register(r'term-summaries', StudentTermSummaryViewSet, basename='term-summary')
router.register(r'audits', ResultWorkflowAuditViewSet, basename='result-audit')
router.register(r'publication-holds', ResultPublicationHoldViewSet, basename='result-publication-hold')

app_name = 'examinations'

urlpatterns = [
    path('historical-results/imports/', HistoricalResultsImportJobsView.as_view(), name='historical-results-imports'),
    path('historical-results/imports/<uuid:job_id>/', HistoricalResultsImportJobStatusView.as_view(), name='historical-results-import-status'),
    path('historical-results/imports/<uuid:job_id>/process-next/', HistoricalResultsImportJobProcessNextView.as_view(), name='historical-results-import-process-next'),
    path('historical-results/my/', MyHistoricalResultsView.as_view(), name='my-historical-results'),
    path('historical-results/students/<uuid:student_id>/', StudentHistoricalResultsView.as_view(), name='student-historical-results'),
    path('historical-results/records/<uuid:record_id>/pdf/', HistoricalResultDownloadView.as_view(), name='historical-result-pdf'),
    path('historical-results/verify/<str:reference>/', HistoricalResultPublicVerificationView.as_view(), name='historical-result-verify'),
    path('result-processing/jobs/', ResultProcessingJobStartView.as_view(), name='result-processing-job-start'),
    path('result-processing/jobs/<uuid:job_id>/', ResultProcessingJobStatusView.as_view(), name='result-processing-job-status'),
    path('result-processing/jobs/<uuid:job_id>/process-next/', ResultProcessingJobNextBatchView.as_view(), name='result-processing-job-next'),
    path('result-processing/jobs/<uuid:job_id>/cancel/', ResultProcessingJobCancelView.as_view(), name='result-processing-job-cancel'),
    path('scores/submission-monitor/', ScoreSubmissionMonitorView.as_view(), name='score-submission-monitor'),
    path('scores/subject-gradebook/', SubjectPerformanceAnalyticsView.as_view(), name='subject-performance-gradebook'),
    path('public/verify-result/', PublicReportCardVerificationView.as_view(), name='public-report-card-verify-serial'),
    path('public/verify-result/<str:token>/', PublicReportCardVerificationView.as_view(), name='public-report-card-verify-token'),
    path('', include(router.urls)),
]