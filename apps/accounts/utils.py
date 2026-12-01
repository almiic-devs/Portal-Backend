from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import IdentitySettings, IdentitySequence

User = get_user_model()


def identity_prefix_for_role(role_name, settings_obj=None):
    settings_obj = settings_obj or IdentitySettings.load()
    mapping = {
        'STUDENT': settings_obj.student_prefix,
        'STAFF': settings_obj.staff_prefix,
        'ADMIN': settings_obj.admin_prefix,
        'SUPER_ADMIN': settings_obj.super_admin_prefix,
    }
    try:
        return mapping[role_name]
    except KeyError as exc:
        raise ValueError(
            f'No generated login ID is configured for role {role_name!r}.'
        ) from exc


@transaction.atomic
def generate_login_id(role_name, reserved_ids=None, year=None):
    """Allocate a unique ID using the existing database sequence table.

    Locking the singleton settings row serialises allocations across account
    creation and bulk imports, including when the sequence row does not yet exist.
    """
    settings_obj, _ = IdentitySettings.objects.get_or_create(
        pk=1,
        defaults={
            'student_prefix': 'STU',
            'staff_prefix': 'STF',
            'admin_prefix': 'ADM',
            'super_admin_prefix': 'SUP',
        },
    )
    settings_obj = IdentitySettings.objects.select_for_update().get(pk=1)

    prefix = identity_prefix_for_role(role_name, settings_obj)
    current_year = int(year or timezone.localdate().year)
    reserved = {
        str(value).strip().casefold()
        for value in (reserved_ids or [])
        if value and str(value).strip()
    }

    sequence, _ = IdentitySequence.objects.get_or_create(
        role_name=role_name,
        prefix=prefix,
        year=current_year,
        defaults={'next_value': 1},
    )
    sequence = IdentitySequence.objects.select_for_update().get(pk=sequence.pk)

    while True:
        number = sequence.next_value
        candidate = f'{prefix}-{current_year}-{number:04d}'
        sequence.next_value = number + 1

        if candidate.casefold() in reserved:
            continue
        if User.objects.filter(login_id__iexact=candidate).exists():
            continue

        sequence.save(update_fields=['next_value', 'updated_at'])
        return candidate


def assert_login_id_available(login_id, exclude_user_id=None):
    value = (login_id or '').strip()
    if not value:
        raise ValueError('Login ID cannot be blank.')

    qs = User.objects.filter(login_id__iexact=value)
    if exclude_user_id:
        qs = qs.exclude(pk=exclude_user_id)
    if qs.exists():
        raise ValueError(
            f'Login ID {value!r} is already assigned to another account.'
        )
    return value
