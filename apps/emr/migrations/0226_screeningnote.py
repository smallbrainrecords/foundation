# The screening module on Fit and well (2026-11-30): a note on one screening
# for one patient. One CreateModel per migration.

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0225_screeningevent'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ScreeningNote',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('screening', models.CharField(max_length=20)),
                ('text', models.TextField()),
                ('source', models.CharField(default='staff', max_length=10)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('client_uuid', models.UUIDField(blank=True, null=True, unique=True)),
                ('author', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('patient', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='screening_notes', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'indexes': [models.Index(fields=['patient', 'screening', 'created_at'], name='emr_screennote_pat')],
            },
        ),
    ]
