from apps.accounts.role_utils import has_role, has_any_role
from rest_framework import permissions
from django.db.models import Q
from apps.students.models import StudentGuardian
from apps.accounts.profile_permissions import is_super_admin_account
from apps.staff.models import TeacherAssignment
from .models import ResultWorkflowStatus, StudentResult, StudentTermSummary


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

        # Staff access is deliberately different for a subject result and a
        # whole-term report card. A subject-teacher assignment must never grant
        # access to the student's complete report card (which contains every
        # subject, totals, positions and remarks).
        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            assignments = TeacherAssignment.objects.filter(
                staff=user.staff_profile,
                academic_session_id=enrollment.academic_session_id,
                class_obj_id=enrollment.class_obj_id,
                is_active=True,
                staff__user__is_active=True,
                class_obj__is_active=True,
            ).filter(
                Q(class_arm__isnull=True) | Q(class_arm_id=enrollment.class_arm_id)
            )

            is_term_summary = isinstance(obj, StudentTermSummary)
            subject_id = getattr(obj, 'subject_id', None)

            if is_term_summary:
                # Only the assigned class teacher may open a complete report
                # card. Class supervisors and subject teachers use their own
                # narrower workspaces instead.
                assignments = assignments.filter(
                    Q(is_class_teacher=True)
                    | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
                )
            elif isinstance(obj, StudentResult) and subject_id:
                # Subject teachers see only their assigned subject. A class
                # teacher may see all subject results for the assigned class.
                assignments = assignments.filter(
                    Q(
                        assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
                        subject_id=subject_id,
                        subject__is_active=True,
                    )
                    | Q(is_class_teacher=True)
                    | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
                )
            else:
                return False

            return assignments.exists()

        # Student check: must own the profile AND result must be published.
        # For a term summary, every underlying subject result must also be
        # published/locked; otherwise the aggregate report card is withheld.
        if has_role(user, 'STUDENT') and hasattr(user, 'student_profile'):
            owns_record = user.student_profile.id == student.id
            if not owns_record or obj.status not in self.PUBLISHED_STATES:
                return False
            if isinstance(obj, StudentTermSummary):
                return not StudentResult.objects.filter(
                    student_enrollment=enrollment,
                    academic_term_id=obj.academic_term_id,
                ).exclude(status__in=self.PUBLISHED_STATES).exists()
            return True

        # Parent check: must be linked via StudentGuardian AND result must be
        # published. Do not expose an aggregate report card if even one
        # underlying subject result is still draft, submitted or under review.
        if has_role(user, 'PARENT'):
            is_linked = StudentGuardian.objects.filter(
                student=student,
                guardian=user
            ).exists()
            if not is_linked or obj.status not in self.PUBLISHED_STATES:
                return False
            if isinstance(obj, StudentTermSummary):
                return not StudentResult.objects.filter(
                    student_enrollment=enrollment,
                    academic_term_id=obj.academic_term_id,
                ).exclude(status__in=self.PUBLISHED_STATES).exists()
            return True

        return False

class IsTeachingStaff(permissions.BasePermission):
    """Allow authenticated teaching staff, including dual-role administrators,
    to submit correction requests when they have a linked staff profile.

    This permission only establishes that the account is a staff account.
    The service layer must still verify the exact active subject/class/session/arm
    assignment before creating a correction request.
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or user.is_superuser:
            return False
        return has_role(user, 'STAFF') and hasattr(user, 'staff_profile')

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
            staff__user__is_active=True,
            class_obj__is_active=True,
        ).filter(
            Q(is_class_teacher=True)
            | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
        ).filter(
            Q(class_arm__isnull=True) | Q(class_arm_id=enrollment.class_arm_id)
        ).exists()



class IsSuperAdminOnly(permissions.BasePermission):
    """Allow only SUPER_ADMIN accounts (or Django root superusers)."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and is_super_admin_account(request.user))
