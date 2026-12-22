"""
For development databases only, once: rename two applied accounts migrations to the live store's names.

This repository first had its own accounts 0010 and 0011. The live store's versions are now the official ones
and make the same tables, so only the history rows change. The live database never needs this.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder

OLD = ("0010_remove_user_issued_password_token_passwordsetuptoken", "0011_alter_user_role")
LIVE = ("0010_id_office", "0011_partner_login")


class Command(BaseCommand):
    help = "Fix 'InconsistentMigrationHistory' for accounts on an older development database."
    requires_migrations_checks = False

    def handle(self, *args, **options):
        recorder = MigrationRecorder(connection)
        applied = {name for app, name in recorder.applied_migrations() if app == "accounts"}
        if applied.issuperset(LIVE) and not applied.intersection(OLD):
            self.stdout.write("Nothing to do: this database already has the live history.")
            return
        if not applied.issuperset(OLD) or applied.intersection(LIVE):
            raise CommandError("This database has neither the old history nor the live one. Nothing was changed.")
        with connection.cursor() as cursor:
            if "accounts_passwordsetuptoken" not in connection.introspection.table_names(cursor):
                raise CommandError("The setup link table is missing. Nothing was changed.")
        with transaction.atomic():
            for old, live in zip(OLD, LIVE):
                recorder.migration_qs.filter(app="accounts", name=old).update(name=live)
        self.stdout.write("Done. Now run: python manage.py migrate")
