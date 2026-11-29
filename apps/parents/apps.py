from django.apps import AppConfig


class ParentsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.parents'
    label = 'parents'
    verbose_name = 'Parent and Guardian Management'
