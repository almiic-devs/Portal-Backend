#!/usr/bin/env bash
set -o errexit

pip install -r requirements.txt
python manage.py migrate --noinput
python manage.py seed_roles

# Initial credentials are needed only when creating/verifying the first
# superuser. They can be removed from the hosting environment afterwards.
if [[ -n "${ADMIN_EMAIL:-}" && -n "${ADMIN_PASSWORD:-}" ]]; then
    python manage.py seed_superuser
else
    echo "ADMIN_EMAIL/ADMIN_PASSWORD not set; skipping initial superuser seeding."
fi

# Do not seed academic calendars, classes, assessment components or grading
# scales on every deploy. Those settings are school-specific and must be
# initialised deliberately after confirming the school's calendar and policy.
echo "Skipping school-specific academic and examination seeding during deployment."

python manage.py collectstatic --noinput
