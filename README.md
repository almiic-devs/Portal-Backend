# MIIC Backend — Setup and Operational Notes

## Production setup

When the backend is deployed (for example, on Render), sign in to Django Admin using the administrator credentials configured in the deployment environment. Use Django Admin only for initial school setup and emergency maintenance; routine school operations should use the API and portal interfaces.

Initial setup checklist:

1. Configure school settings and the current academic session/term.
2. Create departments and designations.
3. Review classes and class arms; archive or deactivate unwanted records rather than deleting records with academic history.
4. Configure class subjects and academic-track rules before student course registration begins.
5. Configure assessment components and grading scales.

## Database migrations and seed data

Run migrations after every backend update:

```powershell
python manage.py migrate
```

Seed the required reference data as appropriate for a new installation:

```powershell
python manage.py seed_roles
python manage.py seed_superuser
python manage.py seed_academics
python manage.py seed_examinations
```

To seed grading scales and active-term components, run `seed_examinations`. To seed components across all terms in the current session:

```powershell
python manage.py seed_examinations --all-terms
```

## Senior secondary subject registration

Subject registration is tied to each student's academic-session enrolment. The enrolment records an academic track: `SCIENCE`, `ARTS`, `COMMERCIAL` or `GENERAL`.

Administrators configure the class curriculum under **Classes → Edit Class → Class Subjects**:

- **Compulsory** means required for every track.
- **Compulsory for selected tracks** means required only for the selected track(s), for example Chemistry and Physics for Science students.
- **Available tracks** limits which tracks may select a subject. An empty list means all tracks.
- **Choice group** is only for genuine alternatives. Leave it blank for an independently selectable elective. For example, Physics and Chemistry should normally have no shared choice group if a student may select both. Economics and Marketing can share a group with minimum `1` and maximum `1` if exactly one must be selected.
- The class has a default **minimum subject count** and optional minimums for Science, Arts, Commercial and General tracks. Students cannot submit a registration below the applicable minimum.

Students and linked parents use **Course Registration** in their portals. They may save a draft and edit it until submission. Submission locks the selection. Only an administrator can then change the registration. Administrators review and confirm the registration before staff can enter scores or results can be computed. A post-submission administrator correction must be confirmed again. Existing enrolments created before the academic-track feature default to `GENERAL`; an administrator should set each senior student's correct track from the student's **Enrolment history** before registration. New admissions and promotions carry the selected track forward.

The migration also removes the legacy `Science elective` choice group from Chemistry and Physics and marks both as required for the Science track. They remain independently selectable and are not compulsory for Arts or Commercial students. Review the class-subject settings after migration if your school's subject policy differs.

The result pipeline uses each student's confirmed subject registrations. It must not expect every subject assigned to the class from every student. Raw score history is retained; changing a subject that already has score/result history is blocked unless the affected results are reopened and the historical record is handled through the approved workflow.

## Account credentials and password policy

Newly provisioned accounts use the following initial passwords:

| Account type | Login identifier | Initial password |
|---|---|---|
| Student | Student ID / login ID | Exactly the student ID / login ID |
| Staff | Staff ID / login ID | Exactly the staff ID / login ID |
| Parent / guardian | Email address | Exactly the parent's email address |

These are predictable bootstrap credentials and are **not safe as permanent passwords**. The system marks new accounts as `must_change_password` and restricts API access until the user changes the initial password. Share the initial credentials privately and require the user to replace them immediately. Do not reuse these credentials across systems.

Users can change their own passwords from **Change Password** in their portal/account navigation. Administrators can set a password or generate a secure temporary password from **All Users → Account Details → Reset Password**. An administrator-reset password also forces a change at the next sign-in. Existing accounts linked to a new profile are not silently assigned a new password.

API endpoints:

- `POST /api/v1/auth/change-password/` — authenticated self-service password change.
- `POST /api/v1/auth/users/{user_id}/password/` — administrator password reset; omit `new_password` to generate a secure temporary password.

## Tests and validation

Run the backend test suite from the backend directory:

```powershell
python manage.py check
python manage.py test
```

For focused validation, run the relevant `apps.students` and `apps.examinations` test modules after changing registration or result workflows.

## Deployment

Create the PostgreSQL database (for example, `schooldb`), configure environment variables using `.env.example`, run migrations, seed reference data, and deploy the Django application. Never commit `.env` or production secrets.


## Bulk subject-registration approvals

The administrator review queue is available at:

- `GET /api/v1/students/enrollments/subject-approval-queue/`
- `POST /api/v1/students/enrollments/bulk-confirm-subjects/`

Both operations are restricted to administrators. The queue can be filtered by `academic_session`, `class_obj`, `class_arm` and `academic_track`. Bulk confirmation validates each submitted registration against the current class/track curriculum and confirms only valid records. Invalid records are returned in `exceptions` and remain unconfirmed. The endpoint locks only the `StudentEnrollment` rows (`select_for_update(of=('self',))`), avoiding PostgreSQL's prohibition on locking nullable joined rows while retaining protection against concurrent approvals. A regression test covers a valid and an invalid registration in the same bulk request.

## Registered-subject history

`GET /api/v1/students/enrollments/registered-subjects/` returns session-specific registered subjects for the authenticated user's permitted student scope. Administrators can additionally filter by class, arm and track. The endpoint is read-only and uses the same student/parent/staff queryset restrictions as enrolment access.

## Bulk student promotion

- `GET /api/v1/students/promotion-preview/` previews active source-session enrolments by source class and optional class arm, track and destination session.
- `POST /api/v1/students/promote/` promotes the selected `student_ids` into a destination session/class/optional arm.

The preview identifies inactive students and students already enrolled in the destination session. The promotion endpoint revalidates the selected students, destination class/arm capacity, and source-session enrolment before writing. It accepts `destination_arm_mapping` to preserve class-arm groupings when moving a whole class with multiple arms. Source-session enrolments are marked completed; destination enrolments are created with `PROMOTION` type. The operation is restricted to administrators.

## Staff onboarding and record maintenance

`POST /api/v1/staff/provision/` accepts optional multipart fields:

- `employment`: JSON object containing department, designation, employment type, start date and remarks.
- `qualifications`: JSON array of qualification metadata. Use `file_key` to associate an uploaded certificate file with a multipart file field.
- `documents`: JSON array of document metadata. Each item uses `file_key` to associate its uploaded file.

The staff profile, initial employment record, qualifications and documents are created in one database transaction.

Additional authenticated staff-record endpoints:

- `/api/v1/staff/employment/`
- `/api/v1/staff/qualifications/`
- `/api/v1/staff/documents/`

Administrators can create and edit these records. Staff can read their own employment, qualification and document records; profile and record writes remain administrator-only.

Teaching assignment forms can resolve a staff member by exact ID using:

- `GET /api/v1/staff/lookup/?staff_id=STF-YYYY-NNNN`

The endpoint returns only an active matching staff account and is administrator-only.


### Multipart employment parsing

The provisioning endpoint converts multipart request data to a plain dictionary before decoding `employment`, `qualifications` and `documents`. This preserves the nested employment object for DRF nested serializer validation. The initial employment record requires an active department, an active designation, an employment type and a start date. The multipart API regression test is `StaffProvisioningApiTests.test_staff_provision_accepts_photo_and_json_encoded_employment_in_multipart_request`.
