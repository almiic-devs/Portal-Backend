"""Move still-present legacy MEDIA_ROOT files to Cloudinary without deleting originals.

Dry-run by default. Pass --commit to upload files and update their database field
names. Missing files are reported and left unchanged; this command never deletes
legacy files and never changes records whose storage key is already Cloudinary.
"""
from django.apps import apps
from django.core.files.storage import FileSystemStorage
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.conf import settings

from apps.core.storage import CloudinaryMediaStorage, _is_cloudinary_name


class Command(BaseCommand):
    help = 'Migrate existing local MEDIA_ROOT uploads to Cloudinary (dry-run unless --commit).'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true', help='Upload files and update database fields.')
        parser.add_argument('--limit', type=int, default=0, help='Optional maximum number of files to process.')

    def handle(self, *args, **options):
        local = FileSystemStorage(location=settings.MEDIA_ROOT, base_url=settings.MEDIA_URL)
        cloud = CloudinaryMediaStorage()
        commit = options['commit']
        limit = options['limit']
        scanned = migrated = missing = already_cloud = failed = 0

        for model in apps.get_models():
            file_fields = [field for field in model._meta.concrete_fields if getattr(field, 'get_internal_type', lambda: '')() in {'FileField', 'ImageField'}]
            for field in file_fields:
                queryset = model._default_manager.exclude(**{f'{field.name}__isnull': True}).exclude(**{field.name: ''}).only('pk', field.name).iterator(chunk_size=100)
                for instance in queryset:
                    name = getattr(instance, field.name).name
                    if not name:
                        continue
                    scanned += 1
                    if _is_cloudinary_name(name):
                        already_cloud += 1
                        continue
                    if not local.exists(name):
                        missing += 1
                        self.stdout.write(self.style.WARNING(f'MISSING {model._meta.label}.{field.name} pk={instance.pk}: {name}'))
                        continue
                    if limit and migrated >= limit:
                        self.stdout.write('Limit reached; stopping.')
                        break
                    if not commit:
                        self.stdout.write(f'WOULD MIGRATE {model._meta.label}.{field.name} pk={instance.pk}: {name}')
                        continue
                    try:
                        with local.open(name, 'rb') as source:
                            new_name = cloud.save(name, source)
                        with transaction.atomic():
                            setattr(instance, field.name, new_name)
                            instance.save(update_fields=[field.name])
                        migrated += 1
                        self.stdout.write(self.style.SUCCESS(f'MIGRATED {model._meta.label}.{field.name} pk={instance.pk}'))
                    except Exception as exc:
                        failed += 1
                        self.stderr.write(self.style.ERROR(f'FAILED {model._meta.label}.{field.name} pk={instance.pk}: {exc}'))
                if limit and migrated >= limit:
                    break
            if limit and migrated >= limit:
                break

        self.stdout.write('')
        self.stdout.write(f'Scanned: {scanned} | Migrated: {migrated} | Missing: {missing} | Already Cloudinary: {already_cloud} | Failed: {failed}')
        if not commit:
            self.stdout.write(self.style.WARNING('DRY RUN ONLY. Re-run with --commit to upload and update database references.'))
