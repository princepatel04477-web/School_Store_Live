from django.db import migrations


def backfill(apps, schema_editor):
    """PDFs made before versions were kept become the first entry in the history."""
    Request = apps.get_model("schools", "IdCardRequest")
    Artifact = apps.get_model("schools", "IdCardPrintArtifact")
    for req in Request.objects.exclude(print_artifact="").iterator():
        Artifact.objects.get_or_create(
            request_id=req.pk,
            version=req.print_version or 1,
            defaults={
                "file": req.print_artifact.name,
                "template_id": req.template_id,
                "page_count": req.print_page_count,
                "metadata": req.print_metadata,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("schools", "0029_id_card_print_versions")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
