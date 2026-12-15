from django.core.management.base import BaseCommand, CommandError

from apps.academics.compulsory_registration import reconcile_compulsory_registrations
from apps.academics.models import AcademicSession, Class


class Command(BaseCommand):
    help = 'Preview or repair missing compulsory subject subscriptions in one class/session.'

    def add_arguments(self, parser):
        parser.add_argument('--session', required=True, help='Exact academic session name (e.g. 2026/2027)')
        parser.add_argument('--class-code', required=True, help='Exact class code (e.g. JSS1)')
        parser.add_argument('--apply', action='store_true', help='Apply changes; default is a read-only preview.')

    def handle(self, *args, **options):
        try:
            session = AcademicSession.objects.get(name=options['session'])
            class_obj = Class.objects.get(code=options['class_code'], is_active=True)
        except (AcademicSession.DoesNotExist, Class.DoesNotExist) as exc:
            raise CommandError('The specified session or active class does not exist.') from exc

        apply = options['apply']
        result = reconcile_compulsory_registrations(class_obj, session, dry_run=not apply)
        self.stdout.write(f"{'APPLIED' if apply else 'PREVIEW (no changes)'}: {session.name} / {class_obj.name}")
        for key, value in result.items():
            self.stdout.write(f'{key}: {value}')
