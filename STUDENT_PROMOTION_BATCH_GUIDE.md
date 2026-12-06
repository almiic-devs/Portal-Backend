# Resumable Student Promotion

Bulk promotion now uses a database-backed job. The selected student IDs and promotion settings are saved once, then the frontend processes short, independently committed batches.

## API

- `POST /api/v1/students/promotion-jobs/` — validate the selection and create a job.
- `GET /api/v1/students/promotion-jobs/` — list the latest 30 promotion jobs.
- `GET /api/v1/students/promotion-jobs/<job_id>/` — read durable progress and failure details.
- `POST /api/v1/students/promotion-jobs/<job_id>/process-next/` — process the next batch or retry the failed batch.

The default batch size is 10 students. The API accepts an optional `chunk_size` between 1 and 25. The frontend uses the default. Each batch is transactional; successful batches remain committed if a later batch fails.

## Resume behaviour

The job stores the ordered student ID list and a durable processed-student offset. Repeated or delayed process requests lock the job row and read the current offset before selecting the next students. This prevents already committed students from being promoted again. A failed batch is rolled back as a unit, its error is saved, and the job can be resumed after the underlying issue is corrected.

One `StudentPromotionLog` is associated with the entire job. Its promoted count increases only when each batch commits. Existing enrolment rules, compulsory subject registration, arm capacity checks, account hierarchy checks, and audit records are retained.

## Deployment

1. Deploy the updated backend and frontend.
2. Run `python manage.py migrate` on the backend.
3. Build and deploy the frontend as usual.

No Celery worker or Redis service is required for this first implementation. The browser coordinates the short requests; PostgreSQL retains the job and progress so an administrator can resume from Promotion History after a disconnect or browser closure.

## Tests

The backend includes API tests for multi-batch completion, one shared promotion log, audit record counts, replay safety after completion, failed-batch rollback, and resuming without reprocessing committed students.

Run with:

```bash
python manage.py test apps.students.tests.StudentPromotionJobAPITests
```
