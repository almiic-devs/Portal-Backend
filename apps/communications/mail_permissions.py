"""Deny by default, including for administrators with no mailbox grant."""
from rest_framework.permissions import BasePermission

from .models import SchoolMailboxGrant


def active_mail_user(user):
    return bool(user and user.is_authenticated and user.is_active and not user.must_change_password)


def can_manage_mail(user):
    return active_mail_user(user) and (user.is_superuser or user.roles.filter(name='SUPER_ADMIN').exists())


def is_mail_admin(user):
    return active_mail_user(user) and (can_manage_mail(user) or user.roles.filter(name='ADMIN').exists())


def mailbox_capabilities(user, mailbox):
    """Use for future read/send endpoints; disabled mailboxes always deny use."""
    if not mailbox.enabled or not is_mail_admin(user):
        return False, False
    if can_manage_mail(user):
        return True, True
    grant = SchoolMailboxGrant.objects.filter(mailbox=mailbox, user=user).values_list('can_read', 'can_send').first()
    return grant or (False, False)


class IsMailAdmin(BasePermission):
    def has_permission(self, request, view):
        return is_mail_admin(request.user)


class IsMailManager(BasePermission):
    def has_permission(self, request, view):
        return can_manage_mail(request.user)
