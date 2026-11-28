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