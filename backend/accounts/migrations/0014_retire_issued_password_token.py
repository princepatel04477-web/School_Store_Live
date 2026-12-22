from django.db import migrations, models


class AlterFieldIfPresent(migrations.AlterField):
    """Databases made before the history was combined have already dropped this column."""

    def _present(self, app_label, schema_editor, state):
        table = state.apps.get_model(app_label, self.model_name)._meta.db_table
        with schema_editor.connection.cursor() as cursor:
            columns = schema_editor.connection.introspection.get_table_description(cursor, table)
        return self.name in {c.name for c in columns}

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if self._present(app_label, schema_editor, from_state):
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if self._present(app_label, schema_editor, from_state):
            super().database_backwards(app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    """
    The code no longer uses issued_password_token, but the column and its data stay in the database so the
    release before this one can still be put back. The database default lets the new code add users without
    naming the column. Drop it in a later migration, once going back is no longer needed.
    """

    dependencies = [("accounts", "0013_alter_user_role")]

    operations = [
        AlterFieldIfPresent(
            model_name="user",
            name="issued_password_token",
            field=models.TextField(blank=True, default="", db_default=""),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="user", name="issued_password_token")],
        ),
    ]
