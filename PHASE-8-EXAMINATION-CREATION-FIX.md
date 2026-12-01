# Phase 8 hotfix — Examination creation with applicable classes

## Defect
`ExaminationSerializer.validate()` attempted to assign `applicable_classes` directly to an unsaved/in-memory `Examination` instance. Django prohibits direct assignment to a many-to-many relation and raised a `TypeError`, resulting in HTTP 500 when creating an examination scoped to selected classes.

## Correction
The serializer now skips many-to-many fields while building the temporary instance used for `model.clean()` validation. Django REST Framework's standard `ModelSerializer.create()` and `update()` logic then applies the validated many-to-many values using the related manager after saving the instance. The existing session/term/date model validation remains in place.

## Regression test
Added `test_examination_can_be_created_with_applicable_classes`, which creates an examination for two classes and verifies both relations are saved.

## Installation
Extract this ZIP over the backend project root, replacing files. No database model or migration changes are included. Then run:

```powershell
python manage.py check
python manage.py test apps.examinations
```
