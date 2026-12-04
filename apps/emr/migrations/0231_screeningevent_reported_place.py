from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0230_screeningrecordsrequest'),
    ]

    operations = [
        migrations.AddField(
            model_name='screeningevent',
            name='reported_place',
            field=models.CharField(blank=True, default='', max_length=120),
        ),
    ]
