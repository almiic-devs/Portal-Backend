# Phase 8 Backend — Validation and Fix Notes

## User-machine validation received

The following commands passed in the user's Windows development environment:

- `python manage.py check`
- `python manage.py makemigrations --check`
- `python manage.py migrate`

The examination suite ran 16 tests: 15 passed and one exposed a PostgreSQL query incompatibility in the class result workflow.

## Fix applied

`apps/examinations/services.py` previously called `.distinct()` on values extracted from querysets using `select_for_update()`. PostgreSQL rejects `FOR UPDATE` together with `DISTINCT`.

The workflow now retrieves the locked status values without SQL `DISTINCT` and uses Python sets for uniqueness and consistency checks. Row locking is retained.

## Source validation in this packaging environment

- All 136 backend Python files parsed successfully with Python AST.
- No model changes were introduced; no migration is required for this fix.
- ZIP integrity verified.

## Required verification on the configured Windows backend

Run:

```powershell
python manage.py test apps.examinations
```

The full Django test suite was not rerun in this packaging environment because the configured Django application/database environment is not available here.
