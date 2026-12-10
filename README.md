## class teacher fixed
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

The examination report card uses the supplied cream, royal-purple and antique-gold visual identity and is rendered as a single A4 portrait page. Its main banner is generated dynamically from the academic session and term, for example `2026/2027 FIRST TERM EXAMINATION`.

The subject table contains nine columns in this order: `No.`, `Subject`, `C.A`, `Exam`, `Mark Obtained`, `Min Score Obtained`, `Max Score Obtained`, `Grade`, and `Remarks`. The renderer reserves 15 subject lines on every report so the lower assessment and signature sections remain consistently positioned. More than 15 registered subject results are rejected rather than silently omitted or squeezed into an unreadable page.

`C.A` combines all non-examination components, including continuous assessment, assignments, tests and project/practical work, matching the backend's result-computation logic. Examination components are shown in `Exam`. `Min Score Obtained` and `Max Score Obtained` use the class/arm low and high student scores stored on each subject result, not assessment maximum marks. `Remarks` uses the subject's grading-scale remark (for example, Excellent or Very Good), while `Grade` uses the configured grade value.

The lower report-card sections contain affective assessment, psychomotor assessment, one class-teacher remark area, next-term resumption date, and Principal and Examination Committee Chairman signature blocks. The grade key, attendance panel and separate principal-comment panel are not included. The current data model does not store affective/psychomotor ratings, so their rating cells remain blank rather than fabricated. The class-teacher narrative comes from the term-summary `teacher_remarks` field.

School identity, logo and signatory details are configured under **School Settings**. The next resumption date is derived from the next academic term's start date when one exists.

## Result release integrity checks

- Result computation uses each active enrollment's administrator-confirmed subject registrations. A student receives results only for the subjects in that confirmed combination.
- Assessment-component configuration is frozen for an affected class/term once score or computed-result records exist. This protects saved score snapshots and the CA/examination classification used by result computation.
- Grading-scale changes invalidate editable computed results and require recomputation. Approved, published or locked results must be formally reopened before the applicable grading policy can be changed.
- Computation rejects a complete subject score when no active grading-scale entry supplies its grade letter and remark. Approval/publication also verifies the overall average, stored subject grades and the component-score-to-result calculation.
- A whole-class computation (Class arm = **All arms**) calculates both class-wide and within-arm positions. A single-arm computation calculates positions only within that arm. Incomplete results are excluded from ranking denominators.
- Report-card CA, examination and total values are based on the saved computed result. Where a student is exempted from a component, the remaining CA/examination contributions are proportionally adjusted and the affected subject is marked with an asterisk.

## Production media storage for report cards

Report-card PDF generation reads image files through Django's configured storage API. It does not require `FieldFile.path`, so storage backends that implement Django's `open()` interface can supply school logos, student photographs and signatures.

Set `DEFAULT_FILE_STORAGE_BACKEND` in the backend environment to the installed media-storage backend's dotted Python path. If that backend accepts Django storage `OPTIONS`, provide them as JSON in `DEFAULT_FILE_STORAGE_OPTIONS`. The default remains `django.core.files.storage.FileSystemStorage` for local development. On Render, local filesystem media is ephemeral unless it is stored on a persistent disk; for durable production media, configure a remote object-storage backend and its provider credentials. Install the corresponding storage package before selecting its backend. The renderer does not automatically upload existing images or configure a storage provider.
