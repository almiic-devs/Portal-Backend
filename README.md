## PRODUCTION
When deployed to production, let's say Render.com or other sites and the product is live.
Log into your django admin using the Admin settings from `.env`. Navigate to the school settings and set up your school directly from there.

create initial departments
create designations
visit the "class arms" section and delete unwanted arms
visit the "classes" section and delete unwanted classes

PLEASE NOTE: Django admin is not to be manipulated directly like this except setting up the school. other services should use the API endpoints

## DEPLOYMENTS
Create postgressdb named schooldb

seed_accounts
seed_academics
seed_examinations

# Seed grading scales + active term components
python manage.py seed_examinations

# Or seed components across all terms (First, Second, Third) in the current session
python manage.py seed_examinations --all-terms

## Staff portal: My Classes and My Subjects

`GET /api/v1/dashboard/staff/?session_id=<uuid>` now includes `teaching_overview.assigned_classes` in addition to the existing `subject_assignments` and `class_teacher_assignments` collections. The new `assigned_classes` records are derived only from active TeacherAssignment records belonging to the authenticated staff member and selected session. Each scope includes its class, optional arm, authorised student count, assignment types, class-teacher flag and assigned subjects. No new broad staff-list endpoint is introduced.

## Academic results: typed academic-session filter

`GET /api/v1/examinations/term-summaries/?academic_session_name=2026%2F2027` supports a case-insensitive exact academic-session-name filter. The existing UUID `academic_session` filter remains available. Student and parent queryset restrictions still expose only PUBLISHED or LOCKED term summaries.

## Report-card signatories and media

The `SchoolSettings` model now stores optional principal and examination committee chairman names and signature images. Apply the new migration:

```powershell
python manage.py migrate
```

The school-settings endpoint accepts JSON for ordinary settings and multipart form data when uploading a logo or signature image. Uploaded images are limited to 5MB.

## Redesigned report card

The report-card endpoint supports:

- `GET /api/v1/examinations/term-summaries/<id>/report-card/` — structured JSON data.
- `GET /api/v1/examinations/term-summaries/<id>/report-card/?export=html` — reusable Django HTML/CSS print template.
- `GET /api/v1/examinations/term-summaries/<id>/report-card/?export=pdf` — single-page A4 portrait PDF generated with ReportLab Platypus.

The subject table contains exactly ten columns: S/N, Subject, Min Score, Max Score, CA, Project, Exam, Total, Grade and Teacher's Remark. Min/Max values are the computed class/arm low and high scores stored on the subject result, not the assessment maximum. CA combines CA, assignment and test components; Project and Examination components are shown separately.

The current data model has no attendance records or affective/psychomotor rating records. Those report-card fields are therefore intentionally rendered as blank placeholders rather than fabricated values. The per-subject `remark` currently comes from the grading-scale remark; the existing model does not store a separate free-text teacher comment per subject. The class teacher's narrative comment is the existing term-summary `teacher_remarks` field.

School identity and signatory fields are configured under **School Settings**. The next resumption date is derived from the next academic term's start date when one exists.
