from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from rest_framework import generics, serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.filters import OrderingFilter
from rest_framework.pagination import PageNumberPagination

from .permissions import IsAdminOrSuperAdmin
from .profile_permissions import assert_can_edit_user_profile
from .serializers import RoleSerializer

User = get_user_model()



def _directory_queryset():
    return User.objects.all().prefetch_related('roles').select_related(
        'staff_profile', 'student_profile'
    ).order_by('last_name', 'first_name')


class UserDirectorySerializer(serializers.ModelSerializer):
    roles = RoleSerializer(many=True, read_only=True)
    role_names = serializers.ReadOnlyField()
    staff_profile = serializers.SerializerMethodField()
    student_profile = serializers.SerializerMethodField()
    guardian_of = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'login_id', 'phone_number', 'email', 'first_name', 'last_name',
            'is_active', 'is_verified', 'is_superuser', 'must_change_password', 'roles', 'role_names',
            'date_joined', 'last_login', 'staff_profile', 'student_profile',
            'guardian_of',
        ]
        read_only_fields = fields

    def get_staff_profile(self, obj):
        try:
            staff = obj.staff_profile
        except ObjectDoesNotExist:
            return None
        employment = staff.employment_records.select_related('department', 'designation').order_by('-start_date').first()
        return {
            'id': str(staff.id),
            'staff_id': obj.login_id,
            'full_name': f'{staff.first_name} {staff.last_name}'.strip(),
            'phone_number': staff.phone_number,
            'department': employment.department.name if employment else None,
            'designation': employment.designation.name if employment else None,
            'employment_status': employment.status if employment else None,
        }

    def get_student_profile(self, obj):
        try:
            student = obj.student_profile
        except ObjectDoesNotExist:
            return None
        enrollment = student.enrollments.select_related('academic_session', 'class_obj', 'class_arm').order_by('-academic_session__start_date').first()
        return {
            'id': str(student.id),
            'admission_number': obj.login_id,
            'full_name': f'{student.first_name} {student.last_name}'.strip(),
            'status': student.status,
            'current_class': enrollment.class_obj.name if enrollment else None,
            'current_class_arm': enrollment.class_arm.name if enrollment and enrollment.class_arm else None,
            'academic_session': enrollment.academic_session.name if enrollment else None,
        }

    def get_guardian_of(self, obj):
        if not obj.roles.filter(name='PARENT').exists():
            return []
        from apps.students.models import StudentGuardian
        links = StudentGuardian.objects.filter(guardian=obj).select_related('student')
        return [{
            'student_id': str(link.student_id),
            'student_name': f'{link.student.first_name} {link.student.last_name}'.strip(),
            'admission_number': link.student.user.login_id,
            'relationship': link.get_relationship_type_display(),
        } for link in links]


class UserDirectoryUpdateSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'is_active', 'is_verified']

    def validate_email(self, value):
        value = value or None
        if value and User.objects.filter(email__iexact=value).exclude(pk=self.instance.pk).exists():
            raise serializers.ValidationError('Another account already uses this email address.')
        return value

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        # Keep names in the specialised profile aligned with the central account.
        name_fields = {'first_name', 'last_name'} & set(validated_data)
        if name_fields:
            for relation in ('staff_profile', 'student_profile'):
                try:
                    profile = getattr(instance, relation)
                except ObjectDoesNotExist:
                    continue
                for field in name_fields:
                    setattr(profile, field, getattr(instance, field))
                profile.save(update_fields=[*name_fields, 'updated_at'])
        if validated_data.get('is_active') is False:
            try:
                instance.staff_profile.teaching_assignments.filter(is_active=True).update(is_active=False)
            except ObjectDoesNotExist:
                pass
        return instance


class UserDirectoryPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class UserDirectoryListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    serializer_class = UserDirectorySerializer
    pagination_class = UserDirectoryPagination

    def get_queryset(self):
        queryset = _directory_queryset()
        params = self.request.query_params
        role = params.get('role')
        is_active = params.get('is_active')
        is_verified = params.get('is_verified')
        search = (params.get('search') or '').strip()
        if role:
            queryset = queryset.filter(roles__name=role.upper())
        if is_active in ('true', 'false'):
            queryset = queryset.filter(is_active=(is_active == 'true'))
        if is_verified in ('true', 'false'):
            queryset = queryset.filter(is_verified=(is_verified == 'true'))
        if search:
            queryset = queryset.filter(
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search) |
                Q(login_id__icontains=search) |
                Q(phone_number__icontains=search) |
                Q(email__icontains=search)
            )
        return queryset.distinct()


class UserDirectoryDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    serializer_class = UserDirectorySerializer
    queryset = _directory_queryset()
    lookup_field = 'pk'

    def get_serializer_class(self):
        if self.request.method in ('PUT', 'PATCH'):
            return UserDirectoryUpdateSerializer
        return UserDirectorySerializer

    def perform_update(self, serializer):
        target = self.get_object()
        actor = self.request.user
        assert_can_edit_user_profile(actor, target)
        serializer.save()
