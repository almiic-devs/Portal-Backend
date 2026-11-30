# MIIC Phase 8 — Staff Assignment Visibility Fix (Backend)

## Root cause
`TeacherAssignmentSerializer` declared `academic_session`, `class_obj`, `class_arm`, and `subject` as write-only primary-key fields. GET responses therefore omitted the relation IDs required by the staff score-entry client.

## Fix
These relation fields are now readable and writable. Their existing nested `*_details` representations are preserved. No database model or migration changes are required.

## Regression test
Added `test_assignment_read_payload_includes_relation_ids_for_staff_score_entry` to `apps/staff/tests.py`.

## Verify
```powershell
python manage.py check
python manage.py test apps.staff
python manage.py test apps.examinations
```
