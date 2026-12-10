from django.contrib import admin

from .models import (
    Examination,
    AssessmentComponent,
    GradingScale,
    StudentScore,
    StudentResult,
    StudentTermSummary,
    ResultWorkflowAudit,
)


class ReadOnlyExaminationAdmin(admin.ModelAdmin):
    """Keep Django admin from bypassing the portal's validated workflows.

    Examination configuration, score entry, result computation, report-card
    details, and publication are managed through dedicated API services. Direct
    edits in Django admin would bypass their validation, invalidation and audit
    rules. The admin remains available for inspection by users with view/change
    permission, but it cannot create, alter or delete these records.
    """

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        user = getattr(request, 'user', None)
        if not user or not getattr(user, 'is_active', False):
            return False
        if getattr(user, 'is_superuser', False):
            return True

        opts = self.opts
        view_permission = f'{opts.app_label}.view_{opts.model_name}'
        change_permission = f'{opts.app_label}.change_{opts.model_name}'
        return user.has_perm(view_permission) or user.has_perm(change_permission)


@admin.register(Examination)
class ExaminationAdmin(ReadOnlyExaminationAdmin):
    list_display = (
        'name', 'examination_type', 'academic_session', 'academic_term',
        'start_date', 'end_date', 'total_school_days', 'status', 'is_active',
    )
    list_filter = ('examination_type', 'status', 'is_active', 'academic_session')
    search_fields = ('name', 'academic_session__name')
    filter_horizontal = ('applicable_classes',)


@admin.register(AssessmentComponent)
class AssessmentComponentAdmin(ReadOnlyExaminationAdmin):
    list_display = (
        'name', 'code', 'category', 'maximum_score', 'weight_percentage',
        'class_obj', 'academic_session', 'academic_term', 'is_active',
    )
    list_filter = ('category', 'is_active', 'academic_session', 'academic_term', 'class_obj')
    search_fields = ('name', 'code')


@admin.register(GradingScale)
class GradingScaleAdmin(ReadOnlyExaminationAdmin):
    list_display = (
        'grade_letter', 'min_score', 'max_score', 'grade_point', 'remark',
        'education_level', 'academic_session', 'is_active',
    )
    list_filter = ('is_active', 'education_level', 'academic_session')
    search_fields = ('grade_letter', 'remark')


@admin.register(StudentScore)
class StudentScoreAdmin(ReadOnlyExaminationAdmin):
    list_display = (
        'student_enrollment', 'academic_term', 'subject', 'assessment_component',
        'score', 'max_score_snapshot', 'status', 'entered_by',
    )
    list_filter = ('status', 'is_absent', 'is_exempted', 'academic_term', 'subject')
    search_fields = (
        'student_enrollment__student__first_name',
        'student_enrollment__student__last_name',
        'student_enrollment__student__user__login_id',
        'subject__name',
    )


@admin.register(StudentResult)
class StudentResultAdmin(ReadOnlyExaminationAdmin):
    list_display = (
        'student_enrollment', 'academic_term', 'subject', 'ca_total',
        'exam_score', 'total_score', 'grade', 'subject_position', 'status',
    )
    list_filter = ('status', 'grade', 'is_incomplete', 'academic_term', 'subject')
    search_fields = (
        'student_enrollment__student__first_name',
        'student_enrollment__student__last_name',
        'student_enrollment__student__user__login_id',
        'subject__name',
    )


@admin.register(StudentTermSummary)
class StudentTermSummaryAdmin(ReadOnlyExaminationAdmin):
    list_display = (
        'student_enrollment', 'academic_term', 'examination',
        'attendance_days_absent', 'subjects_offered', 'total_score',
        'average_score', 'class_position', 'arm_position', 'status',
    )
    list_filter = ('status', 'academic_term', 'student_enrollment__class_obj')
    search_fields = (
        'student_enrollment__student__first_name',
        'student_enrollment__student__last_name',
        'student_enrollment__student__user__login_id',
    )


@admin.register(ResultWorkflowAudit)
class ResultWorkflowAuditAdmin(ReadOnlyExaminationAdmin):
    list_display = (
        'academic_session', 'academic_term', 'class_obj', 'subject',
        'previous_status', 'new_status', 'performed_by', 'created_at',
    )
    list_filter = ('previous_status', 'new_status', 'academic_session', 'academic_term')
