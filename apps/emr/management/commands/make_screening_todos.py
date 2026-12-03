"""Make the screening todos that are due (2026-12-02).

The screening module's nightly job (SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md,
part B, "Todos" and "Going live without a backfill"; the rules are in
`emr.screening_todos`). **A dry run unless `--apply`.**

    manage.py make_screening_todos                       what tonight would make
    manage.py make_screening_todos --apply               make them (the scheduled job)
    manage.py make_screening_todos --launch 2027-01-05 --days 60
                                                         before launch: each of the first
                                                         60 nights, if launched that day
    manage.py make_screening_todos --backlog             overdue screenings the job will
                                                         never act on, by physician
    manage.py make_screening_todos --backlog --list      ... and each one (ids only)

`--apply` needs the module switched on (`SCREENING_ENABLED`) and the launch
day set (`SCREENING_LAUNCHED_ON`); a dry run may name a launch day with
`--launch` instead. Output is one JSON summary line (ids and counts only,
never a name) plus readable lines.
"""
import datetime
import json
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from emr import screening as rules
from emr import screening_todos


def _date(value, flag):
    try:
        return datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        raise CommandError('%s must be a date like 2027-01-05' % flag)


class Command(BaseCommand):
    help = 'Make the screening todos that are due (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Make the todos.')
        parser.add_argument('--launch', help='Dry run only: the launch day to assume (YYYY-MM-DD).')
        parser.add_argument('--today', help='Dry run only: the day to work out (YYYY-MM-DD).')
        parser.add_argument('--days', type=int, default=0,
                            help='Dry run only: todos each night for this many nights.')
        parser.add_argument('--max', type=int, default=screening_todos.DEFAULT_MAX,
                            help='Most todos made in one run (the rest wait for the next night).')
        parser.add_argument('--patient', type=int, action='append', help='Only this patient (repeatable).')
        parser.add_argument('--backlog', action='store_true',
                            help='Count the overdue screenings the job will never act on, by physician.')
        parser.add_argument('--list', action='store_true', help='With --backlog: list each one (ids only).')

    def handle(self, *args, **options):
        apply = options['apply']
        if apply and (options['launch'] or options['today'] or options['days']):
            raise CommandError('--launch, --today and --days are for dry runs only.')
        if options['max'] < 1:
            raise CommandError('--max must be at least 1.')
        launched = screening_todos.launched_on()
        if apply:
            if not rules.enabled():
                raise CommandError('The screening module is off (SCREENING_ENABLED): nothing made.')
            if launched is None:
                raise CommandError('SCREENING_LAUNCHED_ON is not set to a date: nothing made.')
        assumed = False
        if options['launch']:
            launched = _date(options['launch'], '--launch')
        elif launched is None:
            launched, assumed = timezone.localdate(), True
        today = _date(options['today'], '--today') if options['today'] else timezone.localdate()

        if options['backlog']:
            self._backlog(today, launched, options['patient'], options['list'])
            return
        if options['days']:
            self._forecast(today, launched, options['days'], options['patient'], assumed)
            return

        summary = screening_todos.run(today=today, launched=launched, apply=apply, limit=options['max'],
                                      patient_ids=options['patient'])
        if assumed:
            summary['launch_assumed_today'] = True
        self.stdout.write(json.dumps(summary, sort_keys=True))
        verb = 'Made' if apply else 'Would make'
        count = summary['made'] if apply else summary['would_make']
        self.stdout.write('%s %d screening todo%s for %s (launch %s%s).' % (
            verb, count, '' if count == 1 else 's', today.isoformat(), launched.isoformat(),
            ', assumed: not set' if assumed else ''))
        for key, n in summary['by_screening'].items():
            self.stdout.write('  %-14s %d' % (key, n))
        if summary['waiting_for_cap']:
            self.stdout.write('%d more wait for the next night (--max %d).' % (summary['waiting_for_cap'],
                                                                              options['max']))
        skipped = summary['skipped']
        self.stdout.write('Not made: %d before launch, %d beside an open order, %d already made, '
                          '%d with no Fit and well problem.' % (
                              skipped[screening_todos.BEFORE_LAUNCH], skipped[screening_todos.OPEN_ORDER],
                              skipped[screening_todos.ALREADY_MADE], skipped[screening_todos.NO_FIT_AND_WELL]))

    def _forecast(self, today, launched, days, patient_ids, assumed):
        nights = screening_todos.forecast(today, launched, days, patient_ids=patient_ids)
        totals = defaultdict(int)
        for _, counts in nights:
            for key, n in counts.items():
                totals[key] += n
        self.stdout.write(json.dumps({
            'event': 'screening_todo_forecast', 'today': today.isoformat(), 'launched_on': launched.isoformat(),
            'launch_assumed_today': assumed, 'days': days, 'total': sum(totals.values()),
            'by_screening': dict(sorted(totals.items())),
            'nights': [{'day': day.isoformat(), 'total': sum(c.values()), 'by_screening': dict(sorted(c.items()))}
                       for day, c in nights],
        }, sort_keys=True))
        self.stdout.write('Launch %s: %d todos over %d nights.' % (launched.isoformat(), sum(totals.values()), days))
        for day, counts in nights:
            if counts:
                self.stdout.write('  %s  %3d  %s' % (day.isoformat(), sum(counts.values()), ', '.join(
                    '%s %d' % (k, n) for k, n in sorted(counts.items()))))

    def _backlog(self, today, launched, patient_ids, listing):
        from django.contrib.auth.models import User

        found = screening_todos.review(today, launched, patient_ids=patient_ids)
        by_physician = defaultdict(lambda: defaultdict(int))
        for patient_id, key, due_on, physician_ids in found.backlog:
            for physician_id in physician_ids or (None,):
                by_physician[physician_id][key] += 1
        names = {u.id: (u.get_full_name() or u.username)
                 for u in User.objects.filter(id__in=[p for p in by_physician if p])}
        self.stdout.write(json.dumps({
            'event': 'screening_backlog', 'today': today.isoformat(), 'launched_on': launched.isoformat(),
            'overdue': len(found.backlog),
            'by_physician': {str(p or 'none'): dict(sorted(c.items())) for p, c in by_physician.items()},
        }, sort_keys=True))
        self.stdout.write('%d overdue screenings the job will never act on (launch %s), oldest first.' % (
            len(found.backlog), launched.isoformat()))
        for physician_id, counts in sorted(by_physician.items(), key=lambda kv: names.get(kv[0], '~')):
            self.stdout.write('  %-28s %4d  %s' % (names.get(physician_id, 'No physician'), sum(counts.values()),
                                                    ', '.join('%s %d' % kv for kv in sorted(counts.items()))))
        if listing:
            for patient_id, key, due_on, _ in found.backlog:
                self.stdout.write('  patient %d  %-12s due %s' % (patient_id, key, due_on.isoformat()))
