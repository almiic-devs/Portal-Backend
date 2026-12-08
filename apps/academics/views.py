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

    def get_queryset(self):
        queryset = super().get_queryset()
        requested_session_id = self.request.query_params.get('academic_session')
        if requested_session_id:
            return queryset.filter(academic_session_id=requested_session_id)
        # Detail actions are addressed by a globally unique ClassSubject UUID.
        # Do not break existing clients that update a historical row without
        # sending the new session query parameter.
        if self.action in {'retrieve', 'update', 'partial_update', 'destroy'}:
            return queryset
        session_id = _current_academic_session_id()
        return queryset.filter(academic_session_id=session_id) if session_id else queryset.none()

    @staticmethod
    def _has_class_subject_history(class_subject):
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
            or StudentEnrollmentSubject.objects.filter(
                class_subject=class_subject,
            ).exists()
            or TeacherAssignment.objects.filter(
                academic_session_id=class_subject.academic_session_id,
                class_obj_id=class_subject.class_obj_id,
                subject_id=class_subject.subject_id,
            ).exists()
        )

    @staticmethod
    @transaction.atomic
    def _synchronise_enrollments(instance):
        from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        enrollments = StudentEnrollment.objects.filter(
            academic_session=instance.academic_session,
            class_obj=instance.class_obj,
            status__in=active_statuses,
        ).select_related('class_obj', 'academic_session')

        for enrollment in enrollments:
            if instance.is_active and instance.subject.is_active and instance.is_available_for_track(enrollment.academic_track):
                if instance.is_required_for_track(enrollment.academic_track):
                    StudentEnrollmentSubject.objects.get_or_create(
                        student_enrollment=enrollment,
                        class_subject=instance,
                    )

            applicable_links = [
                link for link in enrollment.class_obj.class_subjects.filter(
                    academic_session=enrollment.academic_session,
                    is_active=True, subject__is_active=True
                ).select_related('subject')
                if link.is_available_for_track(enrollment.academic_track)
            ]
            registered_ids = set(enrollment.subject_registrations.values_list(
                'class_subject__subject_id', flat=True
            ))
            minimum_count = enrollment.class_obj.get_minimum_subject_count(enrollment.academic_track, enrollment.academic_session)
            optional_count = sum(
                1 for link in applicable_links
                if not link.is_required_for_track(enrollment.academic_track)
            )
            has_required_choice = any(
                link.choice_group and link.choice_group_min_select > 0
                for link in applicable_links
            )
            needs_student_selection = (
                optional_count > 0
                or has_required_choice
                or len(registered_ids) < minimum_count
            )

            if needs_student_selection:
                StudentEnrollment.objects.filter(pk=enrollment.pk).update(
                    subjects_confirmed=False,
                    updated_at=timezone.now(),
                )
            else:
                submitted_at = enrollment.subjects_submitted_at or timezone.now()
                StudentEnrollment.objects.filter(pk=enrollment.pk).update(
                    subjects_submitted=True,
                    subjects_submitted_at=submitted_at,
                    subjects_confirmed=True,
                    updated_at=timezone.now(),
                )

    def perform_create(self, serializer):
        instance = serializer.save()
        instance.class_obj.get_or_create_session_curriculum(instance.academic_session)
        self._synchronise_enrollments(instance)

    def perform_update(self, serializer):
        instance = serializer.instance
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
        availability_changed = next_available_tracks != instance.available_tracks
        curriculum_changed = (
            next_is_active != instance.is_active
            or next_is_compulsory != instance.is_compulsory
            or next_choice_group != instance.choice_group
            or next_choice_group_min != instance.choice_group_min_select
            or next_choice_group_max != instance.choice_group_max_select
            or availability_changed
            or next_required_tracks != instance.required_for_tracks
        )

        if (relation_changed or (instance.is_active and not next_is_active) or availability_changed) and self._has_class_subject_history(instance):
            raise ValidationError('A class-subject link with student, teacher or examination history cannot be reassigned or deactivated. Keep it for historical result integrity.')
        updated = serializer.save()
        updated.class_obj.get_or_create_session_curriculum(updated.academic_session)
        if curriculum_changed:
            self._synchronise_enrollments(updated)

    def perform_destroy(self, instance):
        if self._has_class_subject_history(instance):
            raise ValidationError('This class-subject link has student, teacher or examination history. Keep it for historical result integrity.')
        super().perform_destroy(instance)
