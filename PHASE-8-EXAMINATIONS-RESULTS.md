# MIIC Phase 8 — Examinations & Results

This release completes and hardens the existing examination lifecycle without introducing new database models.

## Included functionality

- Examination calendar CRUD.
- Assessment component configuration and 100% weighting enforcement at computation time.
- Grading-scale configuration with overlapping-range validation.
- Assignment-scoped staff score sheets.
- Bulk score entry and subject score submission.
- Class/arm result computation.
- Incomplete-result detection for every active subject offered by a class.
- Approval, publication, locking and audited reopening.
- Subject-level results and term summaries.
- Student/parent published results and report-card downloads.
- Paginated report-card PDF output with assessment component detail.

## Important backend changes

### New score-sheet endpoint

```http
GET /api/v1/examinations/scores/score-sheet/
    ?academic_term=<uuid>
    &class_obj=<uuid>
    &subject=<uuid>
    &assessment_component=<uuid>
    &class_arm=<uuid>
```

`class_arm` is optional only for a class-wide teaching assignment or an administrator. An arm-specific teacher must request the assigned arm explicitly.

### Existing write/workflow endpoints

```http
POST /api/v1/examinations/scores/bulk-entry/
POST /api/v1/examinations/scores/submit/
POST /api/v1/examinations/term-summaries/compute/
POST /api/v1/examinations/term-summaries/workflow-transition/
```

### Existing read/report endpoints

```http
GET /api/v1/examinations/exams/
GET /api/v1/examinations/components/
GET /api/v1/examinations/grading-scales/
GET /api/v1/examinations/scores/
GET /api/v1/examinations/subject-results/
GET /api/v1/examinations/term-summaries/
GET /api/v1/examinations/term-summaries/<summary_uuid>/report-card/
GET /api/v1/examinations/audits/
```

Append `?export=pdf` to the report-card endpoint to download a PDF.

## Data-integrity rules

1. An arm-specific teacher cannot omit the arm to broaden their access.
2. Only active enrolled or repeating students are included in current score sheets and computations.
3. A subject score sheet cannot be submitted until every active student has a saved score, absence or approved exemption for every applicable component.
4. Class result computation rejects remaining DRAFT score records.
5. Computation creates a result record for every active subject offered by the class, including missing subject assessments, and flags incomplete records.
6. Incomplete results cannot be approved or published.
7. Class-wide workflow transitions reject mixed statuses and mismatched result counts.
8. Reopening approved/published/locked results requires a reason and clears stale approval/publication metadata.
9. Any subsequent score change invalidates the class-wide computed results and summaries to DRAFT; the class must be recomputed before approval or publication.
10. Report-card PDF output is generated as a real paginated PDF using ReportLab Platypus.

## Installation

1. Back up the Django project.
2. Extract the full backend package into the backend project root.
3. Replace the existing source files when prompted.
4. Recreate `.env` from `.env.example` if required; this ZIP intentionally excludes local secrets.
5. Run:

```powershell
python manage.py check
python manage.py makemigrations --check
python manage.py migrate
python manage.py test apps.examinations
```

No model changes are introduced by Phase 8, so `makemigrations --check` should report no changes and no new migration is expected.

## Important

The source archive was statically validated for Python syntax and route/import consistency. A live Django test run requires the project's configured dependencies, database and local environment. Run the commands above on the development machine before deploying.


## PostgreSQL compatibility fix

The class workflow status checks now use Python set de-duplication over the locked querysets instead of SQL DISTINCT. This avoids PostgreSQL's `FOR UPDATE is not allowed with DISTINCT clause` error while retaining row locks.
