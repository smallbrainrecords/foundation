# One operation (concurrent boots race `migrate`; CLAUDE.md).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0246_contactpreference_emergency_list'),
    ]

    operations = [
        migrations.AddField(
            model_name='patientadvocate',
            name='successor',
            field=models.TextField(blank=True, default=''),
        ),
    ]
