from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("helpdesk", "0023_concept_vector"),
    ]

    operations = [
        migrations.AddField(
            model_name="faqversion",
            name="serve_as_written",
            field=models.BooleanField(default=False),
        ),
    ]
