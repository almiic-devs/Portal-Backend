from apps.accounts.role_utils import has_role, has_any_role
from rest_framework import permissions
from django.db.models import Q
from apps.students.models import StudentGuardian
from apps.staff.models import TeacherAssignment
from .models import ResultWorkflowStatus


class IsExamAdminOrReadOnly(permissions.BasePermission):
    """
    Allows full write access to SUPER_ADMIN and ADMIN.
    Allows read-only access to authenticated users.
    """
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        if request.user.is_superuser:
            return True
        return has_any_role(request.user, {'SUPER_ADMIN', 'ADMIN'})


class IsAssignedScoreEntryTeacher(permissions.BasePermission):
    """Only authenticated STAFF accounts with a linked staff profile may use score entry.

    Assignment scope is checked separately for the requested class, arm, subject,
    and academic session. Administrator roles do not grant a score-sheet bypass.
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if not has_role(user, 'STAFF') or not hasattr(user, 'staff_profile'):
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return getattr(view, 'action', None) in {'bulk_entry', 'submit_scores'}


class IsTeacherOrExamAdmin(permissions.BasePermission):
    """
    Allows full access to SUPER_ADMIN and ADMIN.
    Teachers may read their assigned scores and use the validated bulk-entry
    and submission actions. They may not use the generic ModelViewSet
    create/update/delete endpoints, which bypass the dedicated score service.
    """
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return True

        is_teacher = has_role(user, 'STAFF') and hasattr(user, 'staff_profile')
        if not is_teacher:
            return False

        if request.method in permissions.SAFE_METHODS:
            return True

        return getattr(view, 'action', None) in {'bulk_entry', 'submit_scores'}


class CanAccessResultRecord(permissions.BasePermission):
    """
    Object-level permission for StudentResult and StudentTermSummary:
    - SUPER_ADMIN / ADMIN: Full access.
    - STAFF: Read access to results within their assigned classes/subjects.
    - STUDENT: Read-only access to their own PUBLISHED or LOCKED results.
    - PARENT: Read-only access to PUBLISHED or LOCKED results of linked children.
    """
    PUBLISHED_STATES = [ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED]

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False

        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return True

        # Staff, students and parents are read-only on result resources.
        if has_any_role(user, {'STAFF', 'STUDENT', 'PARENT'}):
            return request.method in permissions.SAFE_METHODS

        return False

    def has_object_permission(self, request, view, obj):
        user = request.user
        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return True

        if request.method not in permissions.SAFE_METHODS:
            return False

        enrollment = obj.student_enrollment
        student = enrollment.student

        # Staff check: assigned to the class or subject in that session
        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            assignments = TeacherAssignment.objects.filter(
                staff=user.staff_profile,
                academic_session=enrollment.academic_session,
                class_obj=enrollment.class_obj,
                is_active=True
            ).filter(
                Q(class_arm__isnull=True) | Q(class_arm_id=enrollment.class_arm_id)
            )

            # Subject-level results require an assignment for that subject,
            # unless the staff member has a class-level assignment (subject=None).
            subject_id = getattr(obj, 'subject_id', None)
            if subject_id:
                assignments = assignments.filter(
                    Q(subject_id=subject_id) | Q(subject__isnull=True)
                )
            return assignments.exists()

        # Student check: must own the profile AND result must be published
        if has_role(user, 'STUDENT') and hasattr(user, 'student_profile'):
            return (
                user.student_profile.id == student.id
                and obj.status in self.PUBLISHED_STATES
            )

        # Parent check: must be linked via StudentGuardian AND result must be published
        if has_role(user, 'PARENT'):
            is_linked = StudentGuardian.objects.filter(
                student=student,
                guardian=user
            ).exists()
            return is_linked and obj.status in self.PUBLISHED_STATES

        return False

class IsTeachingStaff(permissions.BasePermission):
    """Allow authenticated staff teachers to submit score correction requests."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or user.is_superuser:
            return False
        return has_role(user, 'STAFF') and hasattr(user, 'staff_profile') and not has_any_role(
            user, {'ADMIN', 'SUPER_ADMIN'}
        )

class CanManageClassTeacherReportCard(permissions.BasePermission):
    """
    Allow administrators to manage report-card details and allow STAFF users
    to update only students in a class/session/arm for which they are the
    active, assigned class teacher.
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return True
        return has_role(user, 'STAFF') and hasattr(user, 'staff_profile')

    def has_object_permission(self, request, view, obj):
        user = request.user
        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return True
        if not has_role(user, 'STAFF') or not hasattr(user, 'staff_profile'):
            return False

        enrollment = obj.student_enrollment
        return TeacherAssignment.objects.filter(
            staff=user.staff_profile,
            academic_session_id=enrollment.academic_session_id,
            class_obj_id=enrollment.class_obj_id,
            is_active=True,
            is_class_teacher=True,
        ).filter(
            Q(class_arm__isnull=True) | Q(class_arm_id=enrollment.class_arm_id)
        ).exists()

