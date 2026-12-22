from io import StringIO

from django.core.management import CommandError, call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase

from accounts.management.commands.adopt_live_account_history import LIVE, OLD
from accounts.models import User


class MigrationHistoryTests(TestCase):
    def test_the_live_migrations_come_first_and_there_is_one_end(self):
        """The live database has applied these, in this order. Renaming or reordering them breaks its upgrade."""
        loader = MigrationLoader(connection)
        plan = [n for a, n in loader.graph.forwards_plan(("accounts", "0012_teacher_onboarding")) if a == "accounts"]
        self.assertEqual(plan[-4:], ["0009_merge_web_live_and_main", *LIVE, "0012_teacher_onboarding"])
        self.assertIn(("orders", "0016_merge_web_live_and_main"),
                      loader.graph.node_map[("partners", "0001_initial")].parents)
        self.assertEqual(loader.detect_conflicts(), {})

    def test_users_are_added_without_naming_the_kept_password_column(self):
        user = User.objects.create(username="history_check")
        with connection.cursor() as cur:
            cur.execute("SELECT issued_password_token FROM accounts_user WHERE username = 'history_check'")
            self.assertEqual(cur.fetchone()[0], "")
        self.assertFalse(hasattr(user, "issued_password_token"))

    def test_an_older_development_database_takes_the_live_names(self):
        rows = MigrationRecorder(connection).migration_qs.filter(app="accounts")
        for old, live in zip(OLD, LIVE):
            rows.filter(name=live).update(name=old)
        call_command("adopt_live_account_history", stdout=StringIO())
        self.assertEqual(rows.filter(name__in=LIVE).count(), 2)
        self.assertFalse(rows.filter(name__in=OLD).exists())
        out = StringIO()
        call_command("adopt_live_account_history", stdout=out)
        self.assertIn("Nothing to do", out.getvalue())
        rows.filter(name=LIVE[0]).delete()
        with self.assertRaises(CommandError):
            call_command("adopt_live_account_history", stdout=StringIO())
