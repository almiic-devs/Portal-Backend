import datetime
from django.db import transaction
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from apps.accounts.models import Role
from .models import Staff, StaffEmployment, Department, Designation, StaffQualification, StaffDocument

User = get_user_model()

def generate_staff_identifier():
    """
    Atomically generates the next unique staff identifier for the current year.
    Format: STF-YYYY-XXXX (e.g., STF-2026-0001)
    Uses select_for_update() to lock database rows and prevent race conditions.
    """
    current_year = datetime.date.today().year
    prefix = f"STF-{current_year}-"
    
    with transaction.atomic():
        last_user = (
            User.objects.filter(login_id__startswith=prefix)
            .select_for_update()
            .order_by('login_id')
            .last()
        )
        
        if last_user and last_user.login_id:
            try:
                last_seq = int(last_user.login_id.split('-')[-1])
                new_seq = last_seq + 1
            except ValueError:
                new_seq = 1
        else:
            new_seq = 1
            
        return f"{prefix}{new_seq:04d}"


@transaction.atomic
def provision_staff_account(validated_data, admin_user=None):
    """
    Atomically creates a Staff profile and STAFF role.

    When `existing_user` is supplied, the existing identity is reused.
    Its login_id is preserved; one is generated only when the account has none.
    """
    validated_data = dict(validated_data)
    employment_data = validated_data.pop('employment', None)
    qualifications_data = validated_data.pop('qualifications', [])
    documents_data = validated_data.pop('documents', [])
    existing_user = validated_data.pop('existing_user', None)

    if existing_user is not None:
        user = User.objects.select_for_update().get(pk=existing_user.pk)
        if not user.is_active:
            raise ValidationError({'existing_user_id': 'The selected account is inactive.'})
        if hasattr(user, 'staff_profile'):
            raise ValidationError({
                'existing_user_id': 'This account already has a Staff profile. Restore its STAFF role through role management instead.'
            })

        updates = []
        if not user.login_id:
            user.login_id = generate_staff_identifier()
            updates.append('login_id')

        email = validated_data.get('email')
        if email:
            if user.email and user.email.casefold() != email.casefold():
                raise ValidationError({'email': 'The supplied email does not match the existing account.'})
            if not user.email:
                user.email = email
                updates.append('email')

        first_name = validated_data.get('first_name') or user.first_name
        last_name = validated_data.get('last_name') or user.last_name
        if not first_name or not last_name:
            raise ValidationError('First name and last name are required to create a Staff profile.')
        if user.first_name != first_name:
            user.first_name = first_name
            updates.append('first_name')
        if user.last_name != last_name:
            user.last_name = last_name
            updates.append('last_name')
        if updates:
            user.save(update_fields=list(dict.fromkeys(updates + ['updated_at'])))
        temp_password = None
    else:
        staff_id = generate_staff_identifier()
        temp_password = staff_id
        user = User.objects.create_user(
            login_id=staff_id,
            email=validated_data.get('email'),
            password=temp_password,
            first_name=validated_data['first_name'],
            last_name=validated_data['last_name'],
            is_active=True,
            is_verified=True if validated_data.get('email') else False,
            must_change_password=True,
        )

    staff_role, _ = Role.objects.get_or_create(
        name=Role.RoleChoices.STAFF,
        defaults={'description': 'Staff member with access to the staff portal.'},
    )
    user.roles.add(staff_role)

    staff = Staff.objects.create(
        user=user,
        first_name=validated_data.get('first_name') or user.first_name,
        middle_name=validated_data.get('middle_name', ''),
        last_name=validated_data.get('last_name') or user.last_name,
        date_of_birth=validated_data.get('date_of_birth'),
        gender=validated_data['gender'],
        nationality=validated_data.get('nationality', 'Nigerian'),
        state_of_origin=validated_data.get('state_of_origin', ''),
        lga=validated_data.get('lga', ''),
        residential_address=validated_data.get('residential_address', ''),
        phone_number=validated_data.get('phone_number', ''),
        emergency_contact_name=validated_data.get('emergency_contact_name', ''),
        emergency_contact_phone=validated_data.get('emergency_contact_phone', ''),
        emergency_contact_relationship=validated_data.get('emergency_contact_relationship', ''),
        bio=validated_data.get('bio', ''),
        administrative_notes=validated_data.get('administrative_notes', '')
    )

    if validated_data.get('passport_photograph'):
        staff.passport_photograph = validated_data['passport_photograph']
        staff.save(update_fields=['passport_photograph', 'updated_at'])

    if employment_data:
        department_value = employment_data.get('department')
        designation_value = employment_data.get('designation')
        department = department_value if isinstance(department_value, Department) else Department.objects.get(pk=department_value)
        designation = designation_value if isinstance(designation_value, Designation) else Designation.objects.get(pk=designation_value)
        employment = StaffEmployment(
            staff=staff,
            department=department,
            designation=designation,
            employment_type=employment_data.get('employment_type', StaffEmployment.EmploymentType.FULL_TIME),
            start_date=employment_data.get('start_date', datetime.date.today()),
            status=StaffEmployment.EmploymentStatus.ACTIVE,
            remarks=employment_data.get('remarks', 'Initial staff employment record.')
        )
        employment.full_clean()
        employment.save()

    for qualification_data in qualifications_data:
        qualification = StaffQualification(staff=staff, **qualification_data)
        qualification.full_clean()
        qualification.save()

    for document_data in documents_data:
        document = StaffDocument(staff=staff, uploaded_by=admin_user, **document_data)
        document.full_clean()
        document.save()

    return staff, temp_password

