from apps.accounts.role_utils import has_role, has_any_role
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from django_filters.rest_framework import DjangoFilterBackend
from django.db import transaction
from django.db.models import Count, Q, Prefetch
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from django.shortcuts import get_object_or_404
from rest_framework.filters import SearchFilter, OrderingFilter

from apps.accounts.permissions import IsAdminOrSuperAdmin
from .models import (
    SchoolSettings,
    AcademicSession,
    AcademicTerm,
    Class,
    ClassArm,
    Subject,
    ClassSubject,
    ClassSessionCurriculum,
)
from .serializers import (
    SchoolSettingsSerializer,
    AcademicSessionSerializer,
    AcademicTermSerializer,
    ClassSerializer,
    ClassListSerializer,
    ClassArmSerializer,
    SubjectSerializer,
    ClassSubjectSerializer,
    ClassSessionCurriculumSerializer,
)
from .compulsory_registration import reconcile_compulsory_registrations
from .filters import (
    AcademicSessionFilter,
    AcademicTermFilter,
    ClassFilter,
    ClassArmFilter,
    SubjectFilter,
    ClassSubjectFilter
)


def _has_related_records(related_managers):
    return any(manager.exists() for manager in related_managers)


def _current_academic_session_id():
    settings_obj = SchoolSettings.objects.only('current_session_id').first()
    if settings_obj and settings_obj.current_session_id:
        return settings_obj.current_session_id
    return AcademicSession.objects.filter(is_current=True).order_by(
        '-start_date'
    ).values_list('pk', flat=True).first() or AcademicSession.objects.order_by(
        '-start_date'
    ).values_list('pk', flat=True).first()


class IsAdminOrReadOnly(permissions.BasePermission):
    """
    Allows read-only access for authenticated users, 
    but restricts create/update/delete to admins/super admins.
    """
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return request.user and request.user.is_authenticated
        return request.user and request.user.is_authenticated and (
            request.user.is_superuser or has_any_role(request.user, {'ADMIN', 'SUPER_ADMIN'})
        )


class SchoolSettingsView(APIView):
    permission_classes = [IsAdminOrReadOnly]
    parser_classes = [JSONParser, FormParser, MultiPartParser]
    serializer_class = SchoolSettingsSerializer

    def get(self, request):
        settings_obj = SchoolSettings.load()
        serializer = SchoolSettingsSerializer(settings_obj, context={'request': request})
        return Response({"success": True, "message": "School settings retrieved.", "data": serializer.data})

    def put(self, request):
        settings_obj = SchoolSettings.load()
        serializer = SchoolSettingsSerializer(settings_obj, data=request.data, partial=True, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response({"success": True, "message": "School settings updated successfully.", "data": serializer.data})
        return Response({"success": False, "message": "Validation failed.", "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)


class AcademicSessionViewSet(viewsets.ModelViewSet):
    queryset = AcademicSession.objects.all()
    serializer_class = AcademicSessionSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = AcademicSessionFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name']
    ordering_fields = ['start_date', 'name']

    def perform_destroy(self, instance):
        if instance.is_current or SchoolSettings.objects.filter(current_session=instance).exists():
            raise ValidationError('The current academic session cannot be deleted. Select another session first.')
        if _has_related_records([
            instance.terms,
            instance.session_enrollments,
            instance.session_teaching_assignments,
            instance.session_class_subjects,
            instance.class_curricula,
            instance.examinations,
            instance.assessment_components,
            instance.promotions_from,
            instance.promotions_to,
            instance.result_audits,
        ]):
            raise ValidationError('This academic session has dependent academic records. Archive it or mark another session current instead of deleting it.')
        super().perform_destroy(instance)


class AcademicTermViewSet(viewsets.ModelViewSet):
    queryset = AcademicTerm.objects.select_related('session').all()
    serializer_class = AcademicTermSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = AcademicTermFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'session__name']
    ordering_fields = ['start_date', 'name']

    def perform_destroy(self, instance):
        if instance.is_current or SchoolSettings.objects.filter(current_term=instance).exists():
            raise ValidationError('The current academic term cannot be deleted. Select another term first.')
        if _has_related_records([
            instance.term_enrollments,
            instance.assessment_components,
            instance.examinations,
            instance.student_scores,
            instance.subject_results,
            instance.term_summaries,
            instance.result_audits,
        ]):
            raise ValidationError('This academic term has dependent student or examination records and cannot be deleted.')
        super().perform_destroy(instance)


class ClassViewSet(viewsets.ModelViewSet):
    queryset = Class.objects.all()
    serializer_class = ClassSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = ClassFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'code']
    ordering_fields = ['display_order', 'name']

    def get_serializer_class(self):
        if self.action == 'list' and self.request.query_params.get('compact', '').lower() in {'1', 'true', 'yes'}:
            return ClassListSerializer
        return ClassSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        session_id = self.request.query_params.get('academic_session') or _current_academic_session_id()
        if self.action == 'list' and self.request.query_params.get('compact', '').lower() in {'1', 'true', 'yes'}:
            subject_count = Count(
                'class_subjects',
                filter=Q(class_subjects__academic_session_id=session_id),
                distinct=True,
            )
            return queryset.annotate(
                arms_count=Count('arms', distinct=True),
                class_subjects_count=subject_count,
            )
        if self.action in {'retrieve', 'list'}:
            subject_rows = ClassSubject.objects.select_related(
                'academic_session', 'subject'
            )
            if session_id:
                subject_rows = subject_rows.filter(academic_session_id=session_id)
            else:
                subject_rows = subject_rows.none()
            return queryset.prefetch_related(
                'arms',
                Prefetch('class_subjects', queryset=subject_rows, to_attr='_session_class_subjects'),
            )
        return queryset

    @action(detail=False, methods=['get'], url_path='statistics')
    def statistics(self, request):
        'Return class directory totals for the current academic session.'
        session_id = _current_academic_session_id()
        totals = Class.objects.aggregate(
            total_classes=Count('id', distinct=True),
            active_classes=Count('id', distinct=True, filter=Q(is_active=True)),
            inactive_classes=Count('id', distinct=True, filter=Q(is_active=False)),
            total_arms=Count('arms', distinct=True),
            total_assignments=Count(
                'class_subjects',
                distinct=True,
                filter=Q(class_subjects__academic_session_id=session_id),
            ),
        )
        return Response(totals)

    @action(detail=True, methods=['get', 'put', 'patch'], url_path='session-curriculum')
    @transaction.atomic
    def session_curriculum(self, request, pk=None):
        class_obj = self.get_object()
        session_id = (
            request.query_params.get('academic_session')
            or request.data.get('academic_session')
            or _current_academic_session_id()
        )
        if not session_id:
            raise ValidationError({'academic_session': 'Select an academic session.'})
        session = get_object_or_404(AcademicSession, pk=session_id)
        curriculum, _created = ClassSessionCurriculum.objects.get_or_create(
            academic_session=session,
            class_obj=class_obj,
            defaults={
                'minimum_subject_count': class_obj.minimum_subject_count,
                'minimum_subjects_by_track': class_obj.minimum_subjects_by_track or {},
            },
        )
        if request.method == 'GET':
            return Response(ClassSessionCurriculumSerializer(
                curriculum, context=self.get_serializer_context()
            ).data)

        serializer = ClassSessionCurriculumSerializer(
            curriculum,
            data=request.data,
            partial=True,
            context=self.get_serializer_context(),
        )
        serializer.is_valid(raise_exception=True)
        curriculum = serializer.save()

        from apps.students.models import StudentEnrollment
        from apps.students.services import validate_enrollment_subject_selection
        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        for enrollment in StudentEnrollment.objects.filter(
            academic_session=session,
            class_obj=class_obj,
            status__in=active_statuses,
        ):
            selected_ids = list(enrollment.subject_registrations.values_list(
                'class_subject__subject_id', flat=True
            ))
            try:
                validate_enrollment_subject_selection(
                    enrollment, selected_ids, for_submission=True
                )
            except (ValidationError, DjangoValidationError):
                StudentEnrollment.objects.filter(pk=enrollment.pk).update(
                    subjects_confirmed=False,
                    updated_at=timezone.now(),
                )
        return Response(ClassSessionCurriculumSerializer(
            curriculum, context=self.get_serializer_context()
        ).data)

    def perform_destroy(self, instance):
        from apps.students.models import StudentPromotionLog

        if _has_related_records([
            instance.arms,
            instance.class_subjects,
            instance.session_curricula,
            instance.class_enrollments,
            instance.assigned_teachers,
            instance.assessment_components,
            instance.examinations,
        ]) or StudentPromotionLog.objects.filter(destination_class=instance).exists():
            raise ValidationError('This class has dependent arms, subjects, student enrollments or academic records. Deactivate it instead of deleting it.')
        super().perform_destroy(instance)


class ClassArmViewSet(viewsets.ModelViewSet):
    queryset = ClassArm.objects.select_related('class_obj').all()
    serializer_class = ClassArmSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = ClassArmFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'code', 'class_obj__name']
    ordering_fields = ['name', 'class_obj__display_order']

    def perform_destroy(self, instance):
        from apps.students.models import StudentPromotionLog

        if _has_related_records([
            instance.arm_enrollments,
            instance.arm_teachers,
            instance.result_audits,
        ]) or StudentPromotionLog.objects.filter(destination_class_arm=instance).exists():
            raise ValidationError('This class arm has student, teacher or result history. Deactivate it instead of deleting it.')
        super().perform_destroy(instance)


class SubjectViewSet(viewsets.ModelViewSet):
    queryset = Subject.objects.all()
    serializer_class = SubjectSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = SubjectFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'code', 'description']
    ordering_fields = ['name', 'code']

    def perform_destroy(self, instance):
        if _has_related_records([
            instance.subject_classes,
            instance.subject_teachers,
            instance.student_scores,
            instance.student_results,
            instance.result_audits,
        ]):
            raise ValidationError('This subject has class, teacher or examination history. Deactivate it instead of deleting it.')
        super().perform_destroy(instance)


class ClassSubjectViewSet(viewsets.ModelViewSet):
    queryset = ClassSubject.objects.select_related(
        'academic_session', 'class_obj', 'subject'
    ).all()
    serializer_class = ClassSubjectSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = ClassSubjectFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['class_obj__name', 'subject__name', 'subject__code']
    ordering_fields = ['class_obj__display_order', 'display_order']

    def get_permissions(self):
        if getattr(self, 'action', None) in {'removal_impact', 'availability_impact', 'apply_junior_subject_to_all'}:
            return [IsAdminOrSuperAdmin()]
        return super().get_permissions()

    def get_queryset(self):
        queryset = super().get_queryset()
        requested_session_id = self.request.query_params.get('academic_session')
        if requested_session_id:
            return queryset.filter(academic_session_id=requested_session_id)
        # Detail actions are addressed by a globally unique ClassSubject UUID.
        # Do not break existing clients that update a historical row without
        # sending the new session query parameter.
        if self.action in {
            'retrieve', 'update', 'partial_update', 'destroy',
            'removal_impact', 'availability_impact',
        }:
            return queryset
        session_id = _current_academic_session_id()
        return queryset.filter(academic_session_id=session_id) if session_id else queryset.none()

    @staticmethod
    def _class_subject_score_queryset(class_subject):
        from apps.examinations.models import StudentScore

        return StudentScore.objects.filter(
            student_enrollment__academic_session_id=class_subject.academic_session_id,
            student_enrollment__class_obj_id=class_subject.class_obj_id,
            academic_term__session_id=class_subject.academic_session_id,
            subject_id=class_subject.subject_id,
        )

    @classmethod
    def _class_subject_removal_impact(cls, class_subject):
        """Return a safe, explainable impact assessment before a curriculum removal."""
        from apps.examinations.models import StudentResult, StudentTermSummary
        from apps.staff.models import TeacherAssignment
        from apps.students.models import StudentEnrollmentSubject

        score_rows = cls._class_subject_score_queryset(class_subject)
        blank_score_rows = score_rows.filter(
            score__isnull=True,
            is_absent=False,
            is_exempted=False,
            status='DRAFT',
            submitted_at__isnull=True,
        ).filter(Q(remarks__isnull=True) | Q(remarks=''))
        cleanable_blank_scores = blank_score_rows.filter(correction_requests__isnull=True)
        protected_blank_scores = blank_score_rows.filter(
            correction_requests__isnull=False
        ).distinct()
        entered_scores = score_rows.exclude(pk__in=blank_score_rows.values('pk'))

        result_rows = StudentResult.objects.filter(
            student_enrollment__academic_session_id=class_subject.academic_session_id,
            student_enrollment__class_obj_id=class_subject.class_obj_id,
            academic_term__session_id=class_subject.academic_session_id,
            subject_id=class_subject.subject_id,
        )
        empty_draft_results = result_rows.filter(
            status='DRAFT',
            ca_total=0,
            exam_score=0,
            total_score=0,
            grade_point=0,
            class_highest=0,
            class_lowest=0,
            class_average=0,
            subject_position__isnull=True,
            is_incomplete=False,
        ).filter(
            (Q(grade__isnull=True) | Q(grade=''))
            & (Q(remark__isnull=True) | Q(remark=''))
        )
        protected_results = result_rows.exclude(pk__in=empty_draft_results.values('pk'))
        from apps.students.models import StudentEnrollment
        class_enrollment_ids = StudentEnrollment.objects.filter(
            academic_session_id=class_subject.academic_session_id,
            class_obj_id=class_subject.class_obj_id,
        ).values('pk')
        summaries = StudentTermSummary.objects.filter(
            student_enrollment_id__in=class_enrollment_ids,
            academic_term__session_id=class_subject.academic_session_id,
        )
        empty_draft_summaries = summaries.filter(
            status='DRAFT',
            subjects_offered=0,
            subjects_passed=0,
            total_score=0,
            average_score=0,
            gpa=0,
            class_position__isnull=True,
            arm_position__isnull=True,
            total_students_in_class=0,
            attendance_total_school_days__isnull=True,
            attendance_days_present__isnull=True,
            attendance_days_absent__isnull=True,
            approved_at__isnull=True,
            published_at__isnull=True,
            affective_assessment={},
            psychomotor_assessment={},
        ).filter(
            (Q(teacher_remarks__isnull=True) | Q(teacher_remarks=''))
            & (Q(principal_remarks__isnull=True) | Q(principal_remarks=''))
        )
        protected_summaries = summaries.exclude(pk__in=empty_draft_summaries.values('pk'))
        registrations = StudentEnrollmentSubject.objects.filter(class_subject=class_subject)
        active_teachers = TeacherAssignment.objects.filter(
            academic_session_id=class_subject.academic_session_id,
            class_obj_id=class_subject.class_obj_id,
            subject_id=class_subject.subject_id,
            is_active=True,
        )
        inactive_teachers = TeacherAssignment.objects.filter(
            academic_session_id=class_subject.academic_session_id,
            class_obj_id=class_subject.class_obj_id,
            subject_id=class_subject.subject_id,
            is_active=False,
        )

        entered_score_count = entered_scores.count()
        protected_blank_count = protected_blank_scores.count()
        draft_result_cleanup_count = empty_draft_results.count()
        result_count = protected_results.count()
        term_summary_count = protected_summaries.count()
        empty_draft_summary_count = empty_draft_summaries.count()
        active_teacher_count = active_teachers.count()
        blockers = []
        if entered_score_count:
            blockers.append(
                f'{entered_score_count} score record(s) contain entered marks, absence/exemption data, submission details or remarks.'
            )
        if protected_blank_count:
            blockers.append(
                f'{protected_blank_count} blank score record(s) have correction history and cannot be cleaned up.'
            )
        if result_count:
            blockers.append(
                f'{result_count} subject result record(s) already exist. Existing result history must be preserved.'
            )
        if term_summary_count:
            blockers.append(
                f'{term_summary_count} term report record(s) contain academic or publication data. Existing report history must be preserved.'
            )
        if active_teacher_count:
            blockers.append(
                f'{active_teacher_count} active teacher assignment(s) must be reassigned or removed first.'
            )

        return {
            'can_remove': not blockers,
            'student_registration_count': registrations.count(),
            'affected_enrollment_count': registrations.values('student_enrollment_id').distinct().count(),
            'blank_score_records_to_clean': cleanable_blank_scores.count(),
            'entered_score_records': entered_score_count,
            'protected_blank_score_records': protected_blank_count,
            'result_records': result_count,
            'draft_result_records_to_clean': draft_result_cleanup_count,
            'term_summary_records': term_summary_count,
            'empty_draft_term_summaries_preserved': empty_draft_summary_count,
            'active_teacher_assignments': active_teacher_count,
            'inactive_teacher_assignments_preserved': inactive_teachers.count(),
            'blockers': blockers,
        }

    @staticmethod
    def _all_academic_tracks():
        from apps.students.models import StudentEnrollment

        return {value for value, _label in StudentEnrollment.AcademicTrack.choices}

    @classmethod
    def _expanded_available_tracks(cls, tracks):
        """An empty available_tracks list means the subject is available to every track."""
        return set(tracks or cls._all_academic_tracks())

    @classmethod
    def _removed_available_tracks(cls, current_tracks, next_tracks):
        return cls._expanded_available_tracks(current_tracks) - cls._expanded_available_tracks(next_tracks)

    @classmethod
    def _class_subject_track_removal_impact(cls, class_subject, removed_tracks):
        """Assess only active enrollments in tracks that are becoming ineligible."""
        from apps.examinations.models import StudentResult, StudentTermSummary
        from apps.staff.models import TeacherAssignment
        from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

        removed_tracks = sorted(set(removed_tracks or []))
        if not removed_tracks:
            return {
                'can_remove': True,
                'removed_tracks': [],
                'student_registration_count': 0,
                'affected_enrollment_count': 0,
                'blank_score_records_to_clean': 0,
                'entered_score_records': 0,
                'protected_blank_score_records': 0,
                'result_records': 0,
                'draft_result_records_to_clean': 0,
                'term_summary_records': 0,
                'empty_draft_term_summaries_preserved': 0,
                'active_teacher_assignments_preserved': 0,
                'blockers': [],
            }

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        affected_enrollments = StudentEnrollment.objects.filter(
            academic_session_id=class_subject.academic_session_id,
            class_obj_id=class_subject.class_obj_id,
            status__in=active_statuses,
            academic_track__in=removed_tracks,
        )
        affected_ids = list(affected_enrollments.values_list('pk', flat=True))
        registrations = StudentEnrollmentSubject.objects.filter(
            class_subject=class_subject,
            student_enrollment_id__in=affected_ids,
        )

        score_rows = cls._class_subject_score_queryset(class_subject).filter(
            student_enrollment_id__in=affected_ids,
        )
        blank_score_rows = score_rows.filter(
            score__isnull=True,
            is_absent=False,
            is_exempted=False,
            status='DRAFT',
            submitted_at__isnull=True,
        ).filter(Q(remarks__isnull=True) | Q(remarks=''))
        cleanable_blank_scores = blank_score_rows.filter(correction_requests__isnull=True)
        protected_blank_scores = blank_score_rows.filter(
            correction_requests__isnull=False
        ).distinct()
        entered_scores = score_rows.exclude(pk__in=blank_score_rows.values('pk'))

        result_rows = StudentResult.objects.filter(
            student_enrollment_id__in=affected_ids,
            academic_term__session_id=class_subject.academic_session_id,
            subject_id=class_subject.subject_id,
        )
        empty_draft_results = result_rows.filter(
            status='DRAFT',
            ca_total=0,
            exam_score=0,
            total_score=0,
            grade_point=0,
            class_highest=0,
            class_lowest=0,
            class_average=0,
            subject_position__isnull=True,
            is_incomplete=False,
        ).filter(
            (Q(grade__isnull=True) | Q(grade=''))
            & (Q(remark__isnull=True) | Q(remark=''))
        )
        protected_results = result_rows.exclude(pk__in=empty_draft_results.values('pk'))

        summaries = StudentTermSummary.objects.filter(
            student_enrollment_id__in=affected_ids,
            academic_term__session_id=class_subject.academic_session_id,
        )
        empty_draft_summaries = summaries.filter(
            status='DRAFT',
            subjects_offered=0,
            subjects_passed=0,
            total_score=0,
            average_score=0,
            gpa=0,
            class_position__isnull=True,
            arm_position__isnull=True,
            total_students_in_class=0,
            attendance_total_school_days__isnull=True,
            attendance_days_present__isnull=True,
            attendance_days_absent__isnull=True,
            approved_at__isnull=True,
            published_at__isnull=True,
            affective_assessment={},
            psychomotor_assessment={},
        ).filter(
            (Q(teacher_remarks__isnull=True) | Q(teacher_remarks=''))
            & (Q(principal_remarks__isnull=True) | Q(principal_remarks=''))
        )
        protected_summaries = summaries.exclude(pk__in=empty_draft_summaries.values('pk'))

        active_teacher_count = TeacherAssignment.objects.filter(
            academic_session_id=class_subject.academic_session_id,
            class_obj_id=class_subject.class_obj_id,
            subject_id=class_subject.subject_id,
            is_active=True,
        ).count()

        entered_score_count = entered_scores.count()
        protected_blank_count = protected_blank_scores.count()
        protected_result_count = protected_results.count()
        protected_summary_count = protected_summaries.count()
        blockers = []
        if entered_score_count:
            blockers.append(
                f'{entered_score_count} score record(s) for the affected track(s) contain entered marks, absence/exemption data, submission details or remarks.'
            )
        if protected_blank_count:
            blockers.append(
                f'{protected_blank_count} blank score record(s) for the affected track(s) have correction history and cannot be cleaned up.'
            )
        if protected_result_count:
            blockers.append(
                f'{protected_result_count} subject result record(s) already exist for the affected track(s). Existing result history must be preserved.'
            )
        if protected_summary_count:
            blockers.append(
                f'{protected_summary_count} term report record(s) contain academic or publication data for the affected track(s). Finalise or resolve these records before changing availability.'
            )

        return {
            'can_remove': not blockers,
            'removed_tracks': removed_tracks,
            'student_registration_count': registrations.count(),
            'affected_enrollment_count': len(affected_ids),
            'blank_score_records_to_clean': cleanable_blank_scores.count(),
            'entered_score_records': entered_score_count,
            'protected_blank_score_records': protected_blank_count,
            'result_records': protected_result_count,
            'draft_result_records_to_clean': empty_draft_results.count(),
            'term_summary_records': protected_summary_count,
            'empty_draft_term_summaries_preserved': empty_draft_summaries.count(),
            # Teacher assignments are class/subject scoped, not track scoped.
            # They remain valid for the tracks that continue to offer the subject.
            'active_teacher_assignments_preserved': active_teacher_count,
            'blockers': blockers,
        }

    @classmethod
    def _cleanup_unavailable_track_dependencies(cls, class_subject, removed_tracks):
        """Remove only unprotected subject data for active enrollments losing track access."""
        from apps.examinations.models import ScoreCorrectionRequest, StudentResult
        from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        # Lock affected active enrolments and repeat the record check inside the
        # write transaction so the preview cannot become a stale approval.
        affected_enrollments = StudentEnrollment.objects.select_for_update().filter(
            academic_session_id=class_subject.academic_session_id,
            class_obj_id=class_subject.class_obj_id,
            status__in=active_statuses,
            academic_track__in=list(removed_tracks),
        )
        affected_ids = list(affected_enrollments.values_list('pk', flat=True))
        impact = cls._class_subject_track_removal_impact(class_subject, removed_tracks)
        if not impact['can_remove']:
            raise ValidationError({
                'detail': 'Track availability cannot be changed safely yet.',
                'removed_tracks': impact.get('removed_tracks', sorted(set(removed_tracks or []))),
                'blockers': impact['blockers'],
                'impact': impact,
            })
        if not affected_ids:
            return []

        empty_draft_results = StudentResult.objects.filter(
            student_enrollment_id__in=affected_ids,
            academic_term__session_id=class_subject.academic_session_id,
            subject_id=class_subject.subject_id,
            status='DRAFT',
            ca_total=0,
            exam_score=0,
            total_score=0,
            grade_point=0,
            class_highest=0,
            class_lowest=0,
            class_average=0,
            subject_position__isnull=True,
            is_incomplete=False,
        ).filter(
            (Q(grade__isnull=True) | Q(grade=''))
            & (Q(remark__isnull=True) | Q(remark=''))
        )
        empty_draft_results.delete()

        registration_rows = StudentEnrollmentSubject.objects.filter(
            class_subject=class_subject,
            student_enrollment_id__in=affected_ids,
        )
        affected_registration_ids = list(
            registration_rows.values_list('student_enrollment_id', flat=True).distinct()
        )
        registration_rows.delete()

        blank_score_rows = cls._class_subject_score_queryset(class_subject).filter(
            student_enrollment_id__in=affected_ids,
            score__isnull=True,
            is_absent=False,
            is_exempted=False,
            status='DRAFT',
            submitted_at__isnull=True,
        ).filter(Q(remarks__isnull=True) | Q(remarks=''))
        blank_score_rows.exclude(
            pk__in=ScoreCorrectionRequest.objects.values('student_score_id')
        ).delete()

        return affected_registration_ids

    @staticmethod
    def _has_class_subject_history(class_subject):
        """Strict guard for changing the identity or class/session of a subject link."""
        from apps.examinations.models import StudentScore, StudentResult
        from apps.staff.models import TeacherAssignment
        from apps.students.models import StudentEnrollmentSubject

        return (
            StudentScore.objects.filter(
                student_enrollment__academic_session_id=class_subject.academic_session_id,
                student_enrollment__class_obj_id=class_subject.class_obj_id,
                subject_id=class_subject.subject_id,
            ).exists()
            or StudentResult.objects.filter(
                student_enrollment__academic_session_id=class_subject.academic_session_id,
                student_enrollment__class_obj_id=class_subject.class_obj_id,
                subject_id=class_subject.subject_id,
            ).exists()
            or StudentEnrollmentSubject.objects.filter(class_subject=class_subject).exists()
            or TeacherAssignment.objects.filter(
                academic_session_id=class_subject.academic_session_id,
                class_obj_id=class_subject.class_obj_id,
                subject_id=class_subject.subject_id,
            ).exists()
        )

    @classmethod
    def _cleanup_removable_class_subject_dependencies(cls, class_subject, impact=None):
        """Remove only generated registrations and truly empty draft score placeholders."""
        from apps.examinations.models import ScoreCorrectionRequest
        from apps.students.models import StudentEnrollmentSubject

        impact = impact or cls._class_subject_removal_impact(class_subject)
        if not impact['can_remove']:
            raise ValidationError({
                'detail': 'This subject cannot be removed safely yet.',
                'blockers': impact['blockers'],
                'impact': impact,
            })

        from apps.examinations.models import StudentResult

        result_rows = StudentResult.objects.filter(
            student_enrollment__academic_session_id=class_subject.academic_session_id,
            student_enrollment__class_obj_id=class_subject.class_obj_id,
            academic_term__session_id=class_subject.academic_session_id,
            subject_id=class_subject.subject_id,
            status='DRAFT',
            ca_total=0,
            exam_score=0,
            total_score=0,
            grade_point=0,
            class_highest=0,
            class_lowest=0,
            class_average=0,
            subject_position__isnull=True,
            is_incomplete=False,
        ).filter(
            (Q(grade__isnull=True) | Q(grade=''))
            & (Q(remark__isnull=True) | Q(remark=''))
        )
        result_rows.delete()

        registration_rows = StudentEnrollmentSubject.objects.filter(class_subject=class_subject)
        affected_enrollment_ids = list(
            registration_rows.values_list('student_enrollment_id', flat=True).distinct()
        )
        registration_rows.delete()

        blank_score_rows = cls._class_subject_score_queryset(class_subject).filter(
            score__isnull=True,
            is_absent=False,
            is_exempted=False,
            status='DRAFT',
            submitted_at__isnull=True,
        ).filter(Q(remarks__isnull=True) | Q(remarks=''))
        # A score row with correction history is deliberately not deleted. The
        # impact check blocks the operation before this point if one exists.
        blank_score_rows.exclude(
            pk__in=ScoreCorrectionRequest.objects.values('student_score_id')
        ).delete()

        return affected_enrollment_ids

    @staticmethod
    @transaction.atomic
    def _synchronise_enrollments(instance, tracks=None, removed=False):
        """Synchronise only the tracks affected by this curriculum change."""
        from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        track_filter = set(tracks) if tracks is not None else ClassSubjectViewSet._all_academic_tracks()
        if not track_filter:
            return

        enrollments = list(StudentEnrollment.objects.filter(
            academic_session_id=instance.academic_session_id,
            class_obj_id=instance.class_obj_id,
            status__in=active_statuses,
            academic_track__in=track_filter,
        ).select_related('class_obj', 'academic_session'))
        if not enrollments:
            return

        applicable_links = list(ClassSubject.objects.filter(
            academic_session_id=instance.academic_session_id,
            class_obj_id=instance.class_obj_id,
            is_active=True,
            subject__is_active=True,
        ).select_related('subject').order_by('display_order', 'subject__name'))
        now = timezone.now()

        for enrollment in enrollments:
            instance_available = (
                not removed
                and instance.is_active
                and instance.subject.is_active
                and instance.is_available_for_track(enrollment.academic_track)
            )
            if not instance_available:
                deleted_count, _ = StudentEnrollmentSubject.objects.filter(
                    student_enrollment=enrollment,
                    class_subject_id=instance.pk,
                ).delete()
                if deleted_count:
                    StudentEnrollment.objects.filter(pk=enrollment.pk).update(
                        subjects_submitted=False,
                        subjects_submitted_at=None,
                        subjects_confirmed=False,
                        updated_at=now,
                    )
            elif instance.is_required_for_track(enrollment.academic_track):
                StudentEnrollmentSubject.objects.get_or_create(
                    student_enrollment=enrollment,
                    class_subject=instance,
                )

            track_links = [
                link for link in applicable_links
                if link.is_available_for_track(enrollment.academic_track)
            ]
            required_links = [
                link for link in track_links
                if link.is_required_for_track(enrollment.academic_track)
            ]
            if required_links:
                StudentEnrollmentSubject.objects.bulk_create(
                    [
                        StudentEnrollmentSubject(
                            student_enrollment=enrollment,
                            class_subject=link,
                        )
                        for link in required_links
                    ],
                    ignore_conflicts=True,
                )

            registered_ids = set(enrollment.subject_registrations.values_list(
                'class_subject__subject_id', flat=True
            ))
            # Preserve an already submitted/confirmed selection when the
            # curriculum change leaves it valid. Reopen only students whose
            # remaining selections no longer satisfy the track's rules.
            from apps.students.services import validate_enrollment_subject_selection
            try:
                validate_enrollment_subject_selection(
                    enrollment,
                    registered_ids,
                    for_submission=True,
                )
            except DjangoValidationError:
                StudentEnrollment.objects.filter(pk=enrollment.pk).update(
                    subjects_submitted=False,
                    subjects_submitted_at=None,
                    subjects_confirmed=False,
                    updated_at=now,
                )

    @transaction.atomic
    def perform_create(self, serializer):
        instance = serializer.save()
        instance.class_obj.get_or_create_session_curriculum(instance.academic_session)
        available_tracks = self._expanded_available_tracks(instance.available_tracks)
        self._synchronise_enrollments(instance, tracks=available_tracks)
        if not getattr(self, '_saving_full_curriculum', False):
            reconcile_compulsory_registrations(instance.class_obj, instance.academic_session)

    @transaction.atomic
    def perform_update(self, serializer):
        instance = ClassSubject.objects.select_for_update().select_related(
            'academic_session', 'class_obj', 'subject'
        ).get(pk=serializer.instance.pk)
        serializer.instance = instance

        next_class = serializer.validated_data.get('class_obj', instance.class_obj)
        next_subject = serializer.validated_data.get('subject', instance.subject)
        next_is_active = serializer.validated_data.get('is_active', instance.is_active)
        next_is_compulsory = serializer.validated_data.get('is_compulsory', instance.is_compulsory)
        next_choice_group = serializer.validated_data.get('choice_group', instance.choice_group)
        next_choice_group_min = serializer.validated_data.get('choice_group_min_select', instance.choice_group_min_select)
        next_choice_group_max = serializer.validated_data.get('choice_group_max_select', instance.choice_group_max_select)
        next_available_tracks = serializer.validated_data.get('available_tracks', instance.available_tracks)
        next_required_tracks = serializer.validated_data.get('required_for_tracks', instance.required_for_tracks)
        next_session = serializer.validated_data.get('academic_session', instance.academic_session)
        relation_changed = (
            next_class.pk != instance.class_obj_id
            or next_subject.pk != instance.subject_id
            or next_session.pk != instance.academic_session_id
        )
        is_active_changed = next_is_active != instance.is_active
        is_compulsory_changed = next_is_compulsory != instance.is_compulsory
        choice_group_changed = next_choice_group != instance.choice_group
        choice_group_min_changed = next_choice_group_min != instance.choice_group_min_select
        choice_group_max_changed = next_choice_group_max != instance.choice_group_max_select
        old_required_tracks = set(instance.required_for_tracks or [])
        required_tracks_changed = set(next_required_tracks or []) != old_required_tracks
        availability_changed = set(next_available_tracks or []) != set(instance.available_tracks or [])
        old_available_tracks = self._expanded_available_tracks(instance.available_tracks)
        new_available_tracks = self._expanded_available_tracks(next_available_tracks)
        removed_tracks = old_available_tracks - new_available_tracks
        added_tracks = new_available_tracks - old_available_tracks
        deactivating = instance.is_active and not next_is_active
        curriculum_changed = (
            is_active_changed
            or is_compulsory_changed
            or choice_group_changed
            or choice_group_min_changed
            or choice_group_max_changed
            or availability_changed
            or required_tracks_changed
        )

        # Moving a subject link to another class/session or changing its subject
        # identity remains prohibited once any academic or assignment history exists.
        if relation_changed and self._has_class_subject_history(instance):
            raise ValidationError(
                'A class-subject link with student, teacher or examination history cannot be reassigned. Keep the existing link for historical record integrity.'
            )

        if deactivating:
            impact = self._class_subject_removal_impact(instance)
            if not impact['can_remove']:
                raise ValidationError({
                    'detail': 'This subject cannot be deactivated safely yet.',
                    'blockers': impact['blockers'],
                    'impact': impact,
                })
            self._cleanup_removable_class_subject_dependencies(instance, impact)
        elif removed_tracks:
            impact = self._class_subject_track_removal_impact(instance, removed_tracks)
            if not impact['can_remove']:
                raise ValidationError({
                    'detail': 'Track availability cannot be changed safely yet.',
                    'removed_tracks': sorted(removed_tracks),
                    'blockers': impact['blockers'],
                    'impact': impact,
                })
            self._cleanup_unavailable_track_dependencies(instance, removed_tracks)

        updated = serializer.save()
        updated.class_obj.get_or_create_session_curriculum(updated.academic_session)
        if curriculum_changed:
            if deactivating:
                affected_tracks = old_available_tracks
            else:
                affected_tracks = set()
                if availability_changed:
                    affected_tracks |= removed_tracks | added_tracks
                if is_active_changed:
                    affected_tracks |= old_available_tracks | new_available_tracks
                if (
                    is_compulsory_changed
                    or choice_group_changed
                    or choice_group_min_changed
                    or choice_group_max_changed
                ):
                    affected_tracks |= new_available_tracks
                if required_tracks_changed:
                    affected_tracks |= old_required_tracks ^ set(next_required_tracks or [])
            self._synchronise_enrollments(updated, tracks=affected_tracks)
        if not getattr(self, '_saving_full_curriculum', False):
            # Even a no-op PATCH can heal existing missing subscriptions.
            reconcile_compulsory_registrations(updated.class_obj, updated.academic_session)

    @action(detail=True, methods=['get'], url_path='removal-impact')
    def removal_impact(self, request, pk=None):
        instance = self.get_object()
        return Response(self._class_subject_removal_impact(instance))

    @action(detail=True, methods=['post'], url_path='availability-impact')
    def availability_impact(self, request, pk=None):
        instance = self.get_object()
        if 'available_tracks' not in request.data:
            raise ValidationError({'available_tracks': 'Provide the intended available track list.'})
        current_tracks = list(instance.available_tracks or [])
        current_required_tracks = list(instance.required_for_tracks or [])
        requested_tracks = request.data.get('available_tracks')
        serializer = self.get_serializer(
            instance,
            data={
                'available_tracks': requested_tracks,
                'required_for_tracks': request.data.get(
                    'required_for_tracks',
                    [
                        track for track in current_required_tracks
                        if track in self._expanded_available_tracks(requested_tracks)
                    ],
                ),
            },
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        next_tracks = serializer.validated_data.get('available_tracks', requested_tracks)
        removed_tracks = self._removed_available_tracks(current_tracks, next_tracks)
        return Response(self._class_subject_track_removal_impact(instance, removed_tracks))

    @action(detail=False, methods=['post'], url_path='sync-curriculum')
    @transaction.atomic
    def sync_curriculum(self, request):
        """Apply a complete class/session curriculum change atomically."""
        session_id = request.data.get('academic_session')
        class_id = request.data.get('class_obj')
        assignments = request.data.get('assignments')
        if not session_id or not class_id:
            raise ValidationError('Both academic_session and class_obj are required.')
        if not isinstance(assignments, list):
            raise ValidationError({'assignments': 'Provide the complete desired subject assignment list.'})

        session = get_object_or_404(AcademicSession, pk=session_id)
        class_obj = get_object_or_404(Class, pk=class_id, is_active=True)
        subject_ids = [item.get('subject') for item in assignments if isinstance(item, dict)]
        if len(subject_ids) != len(assignments) or any(not subject_id for subject_id in subject_ids):
            raise ValidationError({'assignments': 'Every assignment must contain a subject ID.'})
        if len(subject_ids) != len(set(subject_ids)):
            raise ValidationError({'assignments': 'A subject may only appear once in a class curriculum.'})

        existing_rows = list(ClassSubject.objects.select_for_update().filter(
            academic_session=session,
            class_obj=class_obj,
        ).select_related('academic_session', 'class_obj', 'subject'))
        existing_by_subject = {str(row.subject_id): row for row in existing_rows}
        desired_ids = set(str(subject_id) for subject_id in subject_ids)

        self._saving_full_curriculum = True

        # All operations run inside this outer transaction. If one removal or
        # update is unsafe, every change in this curriculum save is rolled back.
        for row in existing_rows:
            if str(row.subject_id) not in desired_ids:
                self.perform_destroy(row)

        for item in assignments:
            payload = {
                **item,
                'academic_session': str(session.pk),
                'class_obj': str(class_obj.pk),
            }
            existing = existing_by_subject.get(str(item['subject']))
            if existing:
                mutable_fields = (
                    'is_compulsory', 'choice_group', 'choice_group_min_select',
                    'choice_group_max_select', 'available_tracks',
                    'required_for_tracks', 'display_order', 'is_active',
                )
                changes = {}
                for field in mutable_fields:
                    desired_value = item.get(field)
                    current_value = getattr(existing, field)
                    if field in {'available_tracks', 'required_for_tracks'}:
                        current_value = current_value or []
                        desired_value = desired_value or []
                    elif field == 'choice_group':
                        current_value = current_value or ''
                        desired_value = desired_value or ''
                    if current_value != desired_value:
                        changes[field] = desired_value
                if changes:
                    serializer = self.get_serializer(existing, data=changes, partial=True)
                    serializer.is_valid(raise_exception=True)
                    self.perform_update(serializer)
            else:
                serializer = self.get_serializer(data=payload)
                serializer.is_valid(raise_exception=True)
                self.perform_create(serializer)

        # Reconcile the final curriculum even if none of its rules changed.
        # Never auto-confirm midway through a multi-subject curriculum edit.
        reconciliation = reconcile_compulsory_registrations(class_obj, session)
        self._saving_full_curriculum = False
        return Response({
            'success': True,
            'message': 'Class curriculum saved successfully.',
            'compulsory_registration_sync': reconciliation,
            'academic_session': str(session.pk),
            'class_obj': str(class_obj.pk),
            'assignment_count': len(assignments),
        })

    @action(detail=False, methods=['post'], url_path='reconcile-compulsory')
    @transaction.atomic
    def reconcile_compulsory(self, request):
        """Repair inherited registrations without changing the saved curriculum."""
        session_id = request.data.get('academic_session')
        class_id = request.data.get('class_obj')
        if not session_id or not class_id:
            raise ValidationError('Both academic_session and class_obj are required.')
        session = get_object_or_404(AcademicSession, pk=session_id)
        class_obj = get_object_or_404(Class, pk=class_id, is_active=True)
        return Response(reconcile_compulsory_registrations(class_obj, session))

    @action(detail=False, methods=['post'], url_path='apply-junior-subject-to-all')
    @transaction.atomic
    def apply_junior_subject_to_all(self, request):
        """One-off, class-wide JSS subject assignment across every active class arm.

        This deliberately avoids the full curriculum synchronisation path. It creates
        or normalises one active compulsory class-subject link, then bulk-adds that
        link to current ENROLLED/REPEATING enrolments. Existing registrations and
        result/score records are left untouched. Enrollment confirmation flags are
        also left untouched because this action must not approve unrelated choices.
        """
        from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

        session_id = request.data.get('academic_session')
        class_id = request.data.get('class_obj')
        subject_id = request.data.get('subject')
        if not session_id or not class_id or not subject_id:
            raise ValidationError('academic_session, class_obj and subject are required.')

        session = get_object_or_404(AcademicSession, pk=session_id)
        class_obj = get_object_or_404(Class, pk=class_id, is_active=True)
        if class_obj.education_level != Class.EducationLevel.JUNIOR_SECONDARY:
            raise ValidationError('This one-off action is only available for Junior Secondary classes.')
        subject = get_object_or_404(Subject, pk=subject_id, is_active=True)

        class_subject, created = ClassSubject.objects.get_or_create(
            academic_session=session,
            class_obj=class_obj,
            subject=subject,
            defaults={
                'is_compulsory': True,
                'choice_group': '',
                'choice_group_min_select': 0,
                'choice_group_max_select': 1,
                'available_tracks': [],
                'required_for_tracks': [],
                'display_order': ClassSubject.objects.filter(
                    academic_session=session, class_obj=class_obj,
                ).count() + 1,
                'is_active': True,
            },
        )
        if not created:
            # The explicit Super Admin action makes this subject compulsory for
            # the whole JSS class, irrespective of legacy track restrictions.
            class_subject.is_compulsory = True
            class_subject.choice_group = ''
            class_subject.choice_group_min_select = 0
            class_subject.choice_group_max_select = 1
            class_subject.available_tracks = []
            class_subject.required_for_tracks = []
            class_subject.is_active = True
            class_subject.save()

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        enrollment_ids = list(StudentEnrollment.objects.filter(
            academic_session=session,
            class_obj=class_obj,
            status__in=active_statuses,
        ).values_list('pk', flat=True))

        existing_ids = set(StudentEnrollmentSubject.objects.filter(
            student_enrollment_id__in=enrollment_ids,
            class_subject=class_subject,
        ).values_list('student_enrollment_id', flat=True))
        missing_ids = [enrollment_id for enrollment_id in enrollment_ids if enrollment_id not in existing_ids]
        StudentEnrollmentSubject.objects.bulk_create(
            [
                StudentEnrollmentSubject(
                    student_enrollment_id=enrollment_id,
                    class_subject=class_subject,
                )
                for enrollment_id in missing_ids
            ],
            ignore_conflicts=True,
            batch_size=500,
        )

        return Response({
            'success': True,
            'message': f'{subject.name} has been applied to active {class_obj.name} enrolments.',
            'subject': str(subject.pk),
            'subject_name': subject.name,
            'class_subject': str(class_subject.pk),
            'class_subject_created': created,
            'enrollments_checked': len(enrollment_ids),
            'registrations_added': len(missing_ids),
            'already_registered': len(existing_ids),
            'class_arms_included': True,
            'enrollment_statuses': active_statuses,
        })

    @transaction.atomic
    def perform_destroy(self, instance):
        instance = ClassSubject.objects.select_for_update().select_related(
            'academic_session', 'class_obj', 'subject'
        ).get(pk=instance.pk)
        impact = self._class_subject_removal_impact(instance)
        if not impact['can_remove']:
            raise ValidationError({
                'detail': 'This subject cannot be removed safely yet.',
                'blockers': impact['blockers'],
                'impact': impact,
            })

        affected_tracks = self._expanded_available_tracks(instance.available_tracks)
        self._cleanup_removable_class_subject_dependencies(instance, impact)
        super().perform_destroy(instance)
        # The deleted link still carries its class/session identifiers, allowing
        # the remaining curriculum to be synchronised only for tracks that lost it.
        self._synchronise_enrollments(instance, tracks=affected_tracks, removed=True)
        if not getattr(self, '_saving_full_curriculum', False):
            reconcile_compulsory_registrations(instance.class_obj, instance.academic_session)
