"""
Multi-role identity management API.

A person has one accounts.User record. Role assignment attaches role records
and, for STAFF/STUDENT, provisions the corresponding one-to-one profile.
PARENT relationships remain in students.StudentGuardian.
"""
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import Role
from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.profile_permissions import (
    assert_can_edit_user_profile,
    is_super_admin_account,
)
from apps.accounts.directory import UserDirectorySerializer
from apps.staff.models import StaffEmployment
from apps.staff.serializers import StaffProvisioningSerializer, StaffSerializer
from apps.students.models import StudentEnrollment, StudentGuardian
from apps.students.serializers import StudentProvisioningSerializer, StudentSerializer
from apps.parents.serializers import ParentProvisionSerializer, ParentDetailSerializer

User = get_user_model()

ROLE_METADATA = {
    Role.RoleChoices.SUPER_ADMIN: {
        "label": "Super Administrator",
        "description": "Full administrative access to the MIIC platform.",
        "profile_required": False,
        "required_profile_fields": [],
    },
    Role.RoleChoices.ADMIN: {
        "label": "Administrator",
        "description": "Administrative access to school management functions.",
        "profile_required": False,
        "required_profile_fields": [],
    },
    Role.RoleChoices.STAFF: {
        "label": "Staff",
        "description": "Staff portal access backed by a Staff profile.",
        "profile_required": True,
        "required_profile_fields": ["gender"],
    },
    Role.RoleChoices.STUDENT: {
        "label": "Student",
        "description": "Student portal access backed by a Student profile.",
        "profile_required": True,
        "required_profile_fields": ["date_of_birth", "gender"],
    },
    Role.RoleChoices.PARENT: {
        "label": "Parent / Guardian",
        "description": "Parent portal access; student links are stored as guardian relationships.",
        "profile_required": False,
        "required_profile_fields": ["email"],
    },
}


def _profile_state(user):
    try:
        staff_profile = user.staff_profile
    except ObjectDoesNotExist:
        staff_profile = None
    try:
        student_profile = user.student_profile
    except ObjectDoesNotExist:
        student_profile = None

    role_names = set(user.roles.values_list("name", flat=True))
    profile_state = {
        "staff": {
            "role_assigned": Role.RoleChoices.STAFF in role_names,
            "profile_exists": staff_profile is not None,
            "complete": (
                Role.RoleChoices.STAFF in role_names and staff_profile is not None
            ),
            "profile_id": str(staff_profile.pk) if staff_profile else None,
        },
        "student": {
            "role_assigned": Role.RoleChoices.STUDENT in role_names,
            "profile_exists": student_profile is not None,
            "complete": (
                Role.RoleChoices.STUDENT in role_names and student_profile is not None
            ),
            "profile_id": str(student_profile.pk) if student_profile else None,
        },
        "parent": {
            "role_assigned": Role.RoleChoices.PARENT in role_names,
            "profile_exists": Role.RoleChoices.PARENT in role_names,
            "complete": Role.RoleChoices.PARENT in role_names,
            "linked_children_count": StudentGuardian.objects.filter(guardian=user).count(),
        },
        "admin": {
            "role_assigned": bool(role_names.intersection({
                Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN
            })) or user.is_superuser,
            "profile_exists": True,
            "complete": bool(role_names.intersection({
                Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN
            })) or user.is_superuser,
        },
    }

    available_portals = []
    if user.is_superuser or role_names.intersection({
        Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN
    }):
        available_portals.append("ADMIN")
    if Role.RoleChoices.STAFF in role_names and staff_profile is not None:
        available_portals.append("STAFF")
    if Role.RoleChoices.STUDENT in role_names and student_profile is not None:
        available_portals.append("STUDENT")
    if Role.RoleChoices.PARENT in role_names:
        available_portals.append("PARENT")

    primary_portal = (
        "ADMIN" if "ADMIN" in available_portals else
        "STAFF" if "STAFF" in available_portals else
        "STUDENT" if "STUDENT" in available_portals else
        "PARENT" if "PARENT" in available_portals else
        "GENERAL"
    )
    return profile_state, available_portals, primary_portal


def _role_catalog_for(actor, target=None):
    actor_is_super = is_super_admin_account(actor)
    assigned = set(target.roles.values_list("name", flat=True)) if target else set()
    catalog = []
    for role_name, meta in ROLE_METADATA.items():
        privileged = role_name in {
            Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN
        }
        allowed = not privileged or actor_is_super
        reason = None if allowed else "Only a SUPER_ADMIN can assign administrative roles."
        catalog.append({
            "name": role_name,
            **meta,
            "assigned": role_name in assigned or (
                role_name == Role.RoleChoices.SUPER_ADMIN and bool(target and target.is_superuser)
            ),
            "assignable": allowed,
            "disabled_reason": reason,
        })
    return catalog


def _role_state_payload(user, actor):
    user = User.objects.prefetch_related("roles").get(pk=user.pk)
    profile_state, portals, primary = _profile_state(user)
    return {
        "user": UserDirectorySerializer(user, context={"request": None}).data,
        "assigned_roles": list(user.roles.order_by("name").values_list("name", flat=True)),
        "profile_state": profile_state,
        "available_portals": portals,
        "primary_portal": primary,
        "role_catalog": _role_catalog_for(actor, user),
    }


def _copy_request_data(request):
    # QueryDict.copy() preserves uploaded files and multipart values.
    try:
        return request.data.copy()
    except AttributeError:
        return dict(request.data)


class RoleCatalogView(APIView):
    """Returns the role catalogue and assignment permissions for the actor."""
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        return Response({
            "success": True,
            "data": {
                "roles": _role_catalog_for(request.user),
                "multi_role_supported": True,
                "identity_model": "One User account may hold multiple roles.",
            },
        })


class UserRoleManagementView(APIView):
    """
    GET: inspect roles and profile completeness for one account.
    POST: add a role to that same account, creating a missing profile when needed.
    """
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    def _get_target(self, pk, lock=False):
        queryset = User.objects.all()
        if lock:
            queryset = queryset.select_for_update()
        try:
            return queryset.get(pk=pk)
        except User.DoesNotExist as exc:
            raise NotFound("The selected user account was not found.") from exc

    def get(self, request, pk):
        target = self._get_target(pk)
        return Response({
            "success": True,
            "data": _role_state_payload(target, request.user),
        })

    @transaction.atomic
    def post(self, request, pk):
        target = self._get_target(pk, lock=True)
        assert_can_edit_user_profile(request.user, target)

        if not target.is_active:
            raise ValidationError({
                "user": "Roles cannot be added to an inactive account. Activate the account first."
            })

        role_name = str(request.data.get("role", "")).strip().upper()
        valid_roles = {choice[0] for choice in Role.RoleChoices.choices}
        if role_name not in valid_roles:
            raise ValidationError({
                "role": f"Choose one of the supported roles: {', '.join(sorted(valid_roles))}."
            })

        if role_name in {Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN}:
            if not is_super_admin_account(request.user):
                raise PermissionDenied("Only a SUPER_ADMIN can assign ADMIN or SUPER_ADMIN roles.")

        role, _ = Role.objects.get_or_create(name=role_name)
        already_assigned = target.roles.filter(pk=role.pk).exists()
        profile_created = False
        profile_data = None
        temporary_password = None
        account_created = False

        if role_name == Role.RoleChoices.STAFF:
            try:
                existing_profile = target.staff_profile
            except ObjectDoesNotExist:
                existing_profile = None

            if existing_profile is not None:
                target.roles.add(role)
                profile_data = StaffSerializer(
                    existing_profile, context={"request": request}
                ).data
            else:
                payload = _copy_request_data(request)
                payload["existing_user_id"] = str(target.pk)
                serializer = StaffProvisioningSerializer(
                    data=payload, context={"request": request}
                )
                serializer.is_valid(raise_exception=True)
                staff, temporary_password = serializer.save(admin_user=request.user)
                profile_created = True
                profile_data = StaffSerializer(
                    staff, context={"request": request}
                ).data

        elif role_name == Role.RoleChoices.STUDENT:
            try:
                existing_profile = target.student_profile
            except ObjectDoesNotExist:
                existing_profile = None

            if existing_profile is not None:
                target.roles.add(role)
                profile_data = StudentSerializer(
                    existing_profile, context={"request": request}
                ).data
            else:
                payload = _copy_request_data(request)
                payload["existing_user_id"] = str(target.pk)
                serializer = StudentProvisioningSerializer(
                    data=payload, context={"request": request}
                )
                serializer.is_valid(raise_exception=True)
                student, temporary_password = serializer.save(admin_user=request.user)
                profile_created = True
                profile_data = StudentSerializer(
                    student, context={"request": request}
                ).data

        elif role_name == Role.RoleChoices.PARENT:
            payload = _copy_request_data(request)
            payload["existing_user_id"] = str(target.pk)
            if not payload.get("email") and target.email:
                payload["email"] = target.email
            serializer = ParentProvisionSerializer(
                data=payload, context={"request": request}
            )
            serializer.is_valid(raise_exception=True)
            parent, temporary_password, account_created = serializer.save()
            # Existing-account role assignment never creates a second User.
            target = parent
            profile_data = ParentDetailSerializer(
                parent,
                context={"request": request},
            ).data

        elif role_name in {Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN}:
            supplied_email = request.data.get("email") or target.email
            if not isinstance(supplied_email, str) or not supplied_email.strip():
                raise ValidationError({
                    "email": "An email address is required for ADMIN and SUPER_ADMIN accounts."
                })
            supplied_email = supplied_email.strip()
            try:
                validate_email(supplied_email)
            except DjangoValidationError as exc:
                raise ValidationError({"email": exc.messages}) from exc
            if target.email and target.email.casefold() != supplied_email.casefold():
                raise ValidationError({
                    "email": "The supplied email must match the existing account. Update the account email separately first."
                })
            if not target.email:
                if User.objects.filter(email__iexact=supplied_email).exclude(pk=target.pk).exists():
                    raise ValidationError({"email": "Another account already uses this email address."})
                target.email = supplied_email
                target.is_verified = False
                target.save(update_fields=["email", "is_verified", "updated_at"])
            target.roles.add(role)

        else:
            target.roles.add(role)

        target.refresh_from_db()
        target = User.objects.prefetch_related("roles").get(pk=target.pk)
        state = _role_state_payload(target, request.user)

        return Response({
            "success": True,
            "message": (
                f"{role_name} role was already assigned; profile details were checked."
                if already_assigned and not profile_created
                else f"{role_name} role assigned successfully."
            ),
            "data": {
                **state,
                "assigned_role": role_name,
                "role_added": not already_assigned,
                "profile_created": profile_created,
                "account_created": account_created,
                "temporary_password": temporary_password,
                "profile": profile_data,
            },
        }, status=status.HTTP_200_OK if already_assigned else status.HTTP_201_CREATED)


class UserRoleRemovalView(APIView):
    """Removes a role without deleting the User or any profile/history records."""
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    @transaction.atomic
    def delete(self, request, pk, role_name):
        try:
            target = User.objects.select_for_update().get(pk=pk)
        except User.DoesNotExist as exc:
            raise NotFound("The selected user account was not found.") from exc

        assert_can_edit_user_profile(request.user, target)

        role_name = role_name.strip().upper()
        valid_roles = {choice[0] for choice in Role.RoleChoices.choices}
        if role_name not in valid_roles:
            raise ValidationError({"role": "Unknown role."})

        role = Role.objects.filter(name=role_name).first()
        if role is None or not target.roles.filter(pk=role.pk).exists():
            raise NotFound("The user does not currently have this role.")

        if target.pk == request.user.pk:
            raise PermissionDenied("You cannot remove roles from your own account through this endpoint.")

        if role_name in {Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN}:
            if not is_super_admin_account(request.user):
                raise PermissionDenied("Only a SUPER_ADMIN can remove administrative roles.")
            if target.is_superuser:
                raise ValidationError({
                    "role": "This account also has Django's is_superuser flag. Demote that separate privilege before removing its administrative role."
                })

        if role_name == Role.RoleChoices.SUPER_ADMIN:
            another_super_admin_exists = User.objects.filter(
                is_active=True,
                roles__name=Role.RoleChoices.SUPER_ADMIN,
            ).exclude(pk=target.pk).distinct().exists()
            if not another_super_admin_exists:
                raise ValidationError({
                    "role": "The last active SUPER_ADMIN role cannot be removed."
                })

        if role_name == Role.RoleChoices.PARENT:
            if StudentGuardian.objects.filter(guardian=target).exists():
                raise ValidationError({
                    "role": "Unlink this account from all students before removing PARENT. Guardian relationships are preserved and must be managed explicitly."
                })

        if role_name == Role.RoleChoices.STAFF:
            try:
                staff = target.staff_profile
            except ObjectDoesNotExist:
                staff = None
            if staff:
                active_employment = staff.employment_records.filter(
                    status=StaffEmployment.EmploymentStatus.ACTIVE
                ).exists()
                active_assignments = staff.teaching_assignments.filter(is_active=True).exists()
                if active_employment or active_assignments:
                    raise ValidationError({
                        "role": "End active employment and teaching assignments before removing STAFF."
                    })

        if role_name == Role.RoleChoices.STUDENT:
            try:
                student = target.student_profile
            except ObjectDoesNotExist:
                student = None
            if student and student.enrollments.filter(
                status__in=[
                    StudentEnrollment.EnrollmentStatus.ENROLLED,
                    StudentEnrollment.EnrollmentStatus.REPEATING,
                ]
            ).exists():
                raise ValidationError({
                    "role": "The student has an active enrollment. Update the enrollment/status before removing STUDENT."
                })

        if target.roles.count() <= 1:
            raise ValidationError({
                "role": "This is the account's last role. Deactivate the account instead of leaving it without an identity role."
            })

        target.roles.remove(role)
        target.refresh_from_db()
        return Response({
            "success": True,
            "message": f"{role_name} role removed. The User account and profile/history records were preserved.",
            "data": _role_state_payload(target, request.user),
        }, status=status.HTTP_200_OK)
