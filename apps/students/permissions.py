from django.db.models import Q
from rest_framework import permissions

from apps.staff.models import TeacherAssignment
from .models import Student, StudentEnrollment, StudentGuardian


def get_staff_authorized_student_queryset(user, queryset=None):
    """Return students enrolled in classes/arms assigned to this staff member.

    Each assignment is kept as an academic-session/class/arm tuple so separate
    filters cannot accidentally expose cross-combinations or historical
    enrollments from sessions the staff member was not assigned to.
    """
    queryset = queryset if queryset is not None else Student.objects.all()
    if not user or not getattr(user, 'is_authenticated', False) or not hasattr(user, 'staff_profile'):
        return queryset.none()

    assignments = TeacherAssignment.objects.filter(
        staff=user.staff_profile,
        is_active=True,
    ).values_list('academic_session_id', 'class_obj_id', 'class_arm_id')

    assignment_scope = Q(pk__in=[])
    for session_id, class_id, class_arm_id in assignments:
        scope = Q(
            enrollments__academic_session_id=session_id,
            enrollments__class_obj_id=class_id,
            enrollments__status__in=[
                StudentEnrollment.EnrollmentStatus.ENROLLED,
                StudentEnrollment.EnrollmentStatus.REPEATING,
            ],
        )
        if class_arm_id:
            scope &= Q(enrollments__class_arm_id=class_arm_id)
        assignment_scope |= scope

    return queryset.filter(assignment_scope).distinct()


class IsStudentAdminOrAuthorizedStaff(permissions.BasePermission):
    """
    Administrators have full access. Staff have read-only access to students
    in their assigned classes/arms. Students and parents have read-only access
    to their own or linked student records.
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return True

        if user.roles.filter(name__in=['STAFF', 'STUDENT', 'PARENT']).exists():
            return request.method in permissions.SAFE_METHODS

        return False

    def has_object_permission(self, request, view, obj):
        user = request.user
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return True

        if request.method not in permissions.SAFE_METHODS:
            return False

        # Resolve student instance whether obj is Student or a related model
        # such as StudentDocument.
        student = obj if isinstance(obj, Student) else getattr(obj, 'student', None)
        if not student:
            return False

        if user.roles.filter(name='STAFF').exists():
            return get_staff_authorized_student_queryset(
                user,
                Student.objects.filter(pk=student.pk),
            ).exists()

        if user.roles.filter(name='STUDENT').exists():
            return hasattr(user, 'student_profile') and user.student_profile == student

        if user.roles.filter(name='PARENT').exists():
            return StudentGuardian.objects.filter(student=student, guardian=user).exists()

        return False
