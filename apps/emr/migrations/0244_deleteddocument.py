# One operation (concurrent boots race `migrate`; CLAUDE.md).

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('emr', '0243_screeningrecordsrequest_release'),
    ]

    operations = [
        migrations.CreateModel(
            name='DeletedDocument',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('deleted_at', models.DateTimeField()),
                ('origin', models.CharField(max_length=16)),
                ('snapshot', models.TextField(default='{}')),
                ('deleted_by', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+',
                                                 to=settings.AUTH_USER_MODEL)),
                ('document', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='trash',
                                                  to='emr.document')),
            ],
            options={
                'indexes': [models.Index(fields=['deleted_by', 'deleted_at'], name='emr_deleteddoc_by_at')],
            },
        ),
    ]
