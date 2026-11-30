# Phase 9 — Student-specific subject registration

## Purpose

Senior secondary students in the same class may offer different subject combinations. The result engine must therefore use the subjects registered to each academic-session enrollment, not every subject assigned to the class.

## Data model

- `ClassSubject.choice_group` identifies optional alternatives. Subjects with the same group name are mutually exclusive for a student; a student may select at most one.
- `StudentEnrollment.subjects_confirmed` records whether the session-specific subject list has been confirmed by an administrator.
- `StudentEnrollmentSubject` links one enrollment to one class-subject assignment. Because the relation is on `StudentEnrollment`, subject choices are isolated by academic session and historical enrolments remain intact.

## Registration behaviour

- Creating an enrollment automatically registers all active compulsory class subjects.
- If the class has elective options, the enrollment remains unconfirmed until an administrator saves its subject combination.
- Creating or changing a class-subject curriculum through the API synchronises new compulsory subjects and marks active enrollments for confirmation when elective options exist.
- A student cannot be removed from a subject after score or result history exists for that subject. Approved, published or locked results must be reopened before a subject combination can change.
- Changing a combination invalidates computed results for that enrollment and session while preserving raw score records.

## API

- `GET /api/v1/students/enrollments/{id}/subjects/` returns available class subjects, current selections, compulsory/elective flags and choice groups.
- `PUT /api/v1/students/enrollments/{id}/subjects/` accepts `{ "subject_ids": ["..."] }` and confirms the selected combination.
- The write action is administrator-only; authorized staff, students and parents retain read-only access according to existing student permissions.

## Result pipeline

- Score-sheet retrieval and submission include only active enrollments registered for the selected subject.
- Bulk score entry rejects unconfirmed enrollments and students not registered for the selected subject.
- Result computation creates subject results only for each student's registered subjects.
- Subject statistics and positions compare only students registered for that subject.
- Term summaries use the student's actual number of registered subjects.
- Approval/publication checks the exact set of `(enrollment, subject)` pairs against registrations rather than `student_count × class_subject_count`.

## Migration

Run:

```bash
python manage.py migrate
```

The migration registers active compulsory subjects for existing enrollments and preserves subjects evidenced by historical scores/results. Existing enrollments in classes with elective options are marked unconfirmed so administrators can review and save the correct combinations before score entry or computation.

## Verification checklist

1. Configure English and Mathematics as compulsory for a senior class.
2. Configure Chemistry as an elective.
3. Configure Economics and Marketing as optional alternatives by assigning both the same choice-group name.
4. Open each student's profile and save the appropriate session-specific combination.
5. Confirm an Arts/Commercial student without Chemistry is absent from Chemistry score sheets.
6. Confirm a Science student registered for Chemistry appears on the Chemistry score sheet.
7. Compute results and verify that only registered subjects appear on each report card.
8. Confirm subject statistics exclude students who do not offer that subject.
9. Attempt to approve results with an incomplete registered subject and verify that approval is blocked.
10. Verify that historical scores prevent removal of a subject from the enrollment.
