"""Make a sign-in for the ID office panel (/id-office).

    python manage.py create_id_office_login idoffice --name "ID desk"

Prints the new password once. Running it again for the same username gives a new password.
"""

import secrets

from django.core.management.base import BaseCommand

from accounts.models import User
from accounts.revocation import revoke_sessions


class Command(BaseCommand):
    help = "Create (or reset) an ID office login and print its password."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--name", default="", help="Shown at the top of the panel.")

    def handle(self, *args, **options):
        username = options["username"].strip()
        user = User.objects.filter(username=username).first()
        if user and user.role != User.Role.ID_OFFICE:
            self.stderr.write(f"{username} already exists as {user.role}. Choose another username.")
            return
        password = secrets.token_urlsafe(9)
        created = user is None
        if created:
            user = User(username=username, role=User.Role.ID_OFFICE)
        if options["name"]:
            user.first_name = options["name"][:150]
        user.is_active = True
        user.must_change_password = False
        user.set_password(password)
        user.save()
        if not created:
            revoke_sessions(user.id)
        self.stdout.write(f"{'Created' if created else 'Reset'} ID office login {username}")
        self.stdout.write(f"Password: {password}")
