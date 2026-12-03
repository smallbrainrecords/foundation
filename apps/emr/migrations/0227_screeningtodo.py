# The screening module's nightly todos (2026-12-02): one row per screening per
# due cycle, so a cycle never gets a second todo. One CreateModel per migration
# (MySQL DDL is not transactional; see the app's CLAUDE.md, "Migrations run
# automatically").

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0226_screeningnote'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ScreeningTodo',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('screening', models.CharField(max_length=20)),
                ('cycle', models.CharField(max_length=32)),
                ('due_on', models.DateField()),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('patient', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='screening_todos', to=settings.AUTH_USER_MODEL)),
                ('todo', models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='screening_todo', to='emr.todo')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('patient', 'screening', 'cycle'), name='emr_screeningtodo_one')],
            },
        ),
    ]
