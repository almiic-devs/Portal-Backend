from rest_framework import viewsets, permissions, status
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter

from apps.accounts.permissions import IsAdminOrSuperAdmin
from .models import (
    SchoolSettings,
    AcademicSession,
    AcademicTerm,
    Class,
    ClassArm,
    Subject,
    ClassSubject
)
from .serializers import (
    SchoolSettingsSerializer,
    AcademicSessionSerializer,
    AcademicTermSerializer,
    ClassSerializer,
    ClassArmSerializer,
    SubjectSerializer,
    ClassSubjectSerializer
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

class IsAdminOrReadOnly(permissions.BasePermission):
    """
    Allows read-only access for authenticated users, 
    but restricts create/update/delete to admins/super admins.
    """
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return request.user and request.user.is_authenticated
        return request.user and request.user.is_authenticated and (
            request.user.is_superuser or request.user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()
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
    queryset = Class.objects.prefetch_related('arms', 'class_subjects').all()
    serializer_class = ClassSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = ClassFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'code']
    ordering_fields = ['display_order', 'name']

    def perform_destroy(self, instance):
        from apps.students.models import StudentPromotionLog

        if _has_related_records([
            instance.arms,
            instance.class_subjects,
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
    queryset = ClassSubject.objects.select_related('class_obj', 'subject').all()
    serializer_class = ClassSubjectSerializer
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = ClassSubjectFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['class_obj__name', 'subject__name', 'subject__code']
    ordering_fields = ['class_obj__display_order', 'display_order']

    @staticmethod
    def _has_class_subject_history(class_obj, subject):
        from apps.examinations.models import StudentScore, StudentResult
        from apps.staff.models import TeacherAssignment

        return (
            StudentScore.objects.filter(
                student_enrollment__class_obj=class_obj,
                subject=subject,
            ).exists()
            or StudentResult.objects.filter(
                student_enrollment__class_obj=class_obj,
                subject=subject,
            ).exists()
            or TeacherAssignment.objects.filter(
                class_obj=class_obj,
                subject=subject,
            ).exists()
        )

    def perform_update(self, serializer):
        instance = serializer.instance
        next_class = serializer.validated_data.get('class_obj', instance.class_obj)
        next_subject = serializer.validated_data.get('subject', instance.subject)
        next_is_active = serializer.validated_data.get('is_active', instance.is_active)
        relation_changed = next_class.pk != instance.class_obj_id or next_subject.pk != instance.subject_id

        if (relation_changed or (instance.is_active and not next_is_active)) and self._has_class_subject_history(
            instance.class_obj,
            instance.subject,
        ):
            raise ValidationError('A class-subject link with teacher or examination history cannot be reassigned or deactivated. Keep it for historical result integrity.')
        serializer.save()

    def perform_destroy(self, instance):
        if self._has_class_subject_history(instance.class_obj, instance.subject):
            raise ValidationError('This class-subject link has teacher or examination history. Keep it for historical result integrity.')
        super().perform_destroy(instance)