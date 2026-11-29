"""
Audit tracking for account identity and role lifecycle changes.

User password hashes and other sensitive fields are deliberately excluded.
Role assignment changes are logged against the affected User so the
/audit/logs/object-history/?model=user&object_id=<uuid> endpoint can return
a complete account-level timeline.
"""
from django.contrib.auth import get_user_model
from django.db.models.signals import m2m_changed, post_save, pre_save
from django.dispatch import receiver

from apps.accounts.models import Role
from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event

User = get_user_model()

TRACKED_USER_FIELDS = (
    "login_id",
    "email",
    "first_name",
    "last_name",
    "is_active",
    "is_verified",
    "is_staff",
    "is_superuser",
)


def _user_snapshot(user):
    return {field: getattr(user, field, None) for field in TRACKED_USER_FIELDS}


@receiver(pre_save, sender=User)
def capture_user_before_state(sender, instance, **kwargs):
    if not instance.pk:
        instance._audit_identity_before = None
        return

    try:
        previous = sender.objects.get(pk=instance.pk)
    except sender.DoesNotExist:
        instance._audit_identity_before = None
        return

    instance._audit_identity_before = _user_snapshot(previous)


@receiver(post_save, sender=User)
def audit_user_identity_save(sender, instance, created, **kwargs):
    current = _user_snapshot(instance)

    if created:
        log_audit_event(
            action=AuditAction.CREATE,
            category=AuditCategory.ACCOUNTS,
            description=f"Created user account: {instance}",
            affected_object=instance,
            new_values=current,
        )
        return

    previous = getattr(instance, "_audit_identity_before", None) or {}
    changed_fields = {
        key: value for key, value in previous.items()
        if current.get(key) != value
    }
    if not changed_fields:
        return

    new_values = {key: current.get(key) for key in changed_fields}
    log_audit_event(
        action=AuditAction.UPDATE,
        category=AuditCategory.ACCOUNTS,
        description=f"Updated user account: {instance}",
        affected_object=instance,
        previous_values=changed_fields,
        new_values=new_values,
    )


@receiver(m2m_changed, sender=User.roles.through)
def audit_user_role_changes(sender, instance, action, reverse, model, pk_set, **kwargs):
    if action == "pre_clear" and not reverse:
        instance._audit_roles_before = list(
            instance.roles.values_list("name", flat=True)
        )
        return

    if action not in {"post_add", "post_remove", "post_clear"}:
        return

    if reverse:
        if not pk_set:
            return
        affected_users = User.objects.filter(pk__in=pk_set).prefetch_related("roles")
        changed_role_names = [instance.name]
        for user in affected_users:
            current = list(user.roles.values_list("name", flat=True))
            if action == "post_add":
                previous = [name for name in current if name not in changed_role_names]
                new = current
            else:
                previous = sorted(set(current + changed_role_names))
                new = current
            log_audit_event(
                action=AuditAction.UPDATE,
                category=AuditCategory.ACCOUNTS,
                description=f"Updated assigned roles for user account: {user}",
                affected_object=user,
                previous_values={"roles": previous},
                new_values={"roles": new},
            )
        return

    user = instance
    current = list(user.roles.values_list("name", flat=True))

    if action == "post_clear":
        previous = getattr(user, "_audit_roles_before", [])
        delattr(user, "_audit_roles_before")
    else:
        changed_role_names = list(
            Role.objects.filter(pk__in=(pk_set or set())).values_list("name", flat=True)
        )
        if action == "post_add":
            previous = [name for name in current if name not in changed_role_names]
        else:
            previous = sorted(set(current + changed_role_names))

    if previous == current:
        return

    log_audit_event(
        action=AuditAction.UPDATE,
        category=AuditCategory.ACCOUNTS,
        description=f"Updated assigned roles for user account: {user}",
        affected_object=user,
        previous_values={"roles": previous},
        new_values={"roles": current},
    )
