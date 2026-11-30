"""Close the old colon module's open todos, each with an Activity row
(2026-11-30; SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, decision 10).

    python manage.py close_legacy_colon_todos                     # dry run: counts, by title
    python manage.py close_legacy_colon_todos --apply [--author USERNAME] [--limit N]
    python manage.py close_legacy_colon_todos --rollback [--author USERNAME]   # reopen them

**Run it at launch, never before** (the plan's segment F): until the screening
module is switched on, these todos are the only colon reminders anyone sees.
`--apply` refuses while `SCREENING_ENABLED` is off; set it on the job as on
the service.

Which todos: every open (`accomplished` false) todo linked to an old colon row
(`ToDo.colon_cancer`), whoever made it: the old nightly job's "patient needs a
plan for colorectal cancer screening" and the widget's own repeat orders
("colonoscopy", "Cologuard", "iFOB"). The dry run lists them by title and says
how many have a due date still ahead, so the owner sees what closes.

Each becomes accomplished (accomplished_at set explicitly: a bulk update skips
`ToDo.save()`) with one TodoActivity row, "Replaced by the screening module",
authored by `--author` if given. No ProblemActivity row: a machine row on every
Fit and well timeline would bury what people wrote (the document-label rule).
The charts' stamps move, so every Mac's copy learns of it.

Undo record: `emr_screening_colon_todo_close` (todo_id, closed_at).
`--rollback` reopens each todo still closed as this command left it
(accomplished_at unchanged) and writes "Reopened: the screening module change
was undone"; the first row stays, as an audit trail does. Drop the table by
hand once the change is accepted.

Batches of 200, one short transaction each (production's db-f1-micro).
Idempotent: a re-run finds nothing open.
"""
import json
import logging
import time
from collections import Counter

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from emr import screening as rules
from emr.models import ToDo, TodoActivity
from emr.mutation_stamp import touch_patient_stamps

_LOGGER = logging.getLogger('smallbrain.screening')

UNDO_TABLE = 'emr_screening_colon_todo_close'
BATCH_SIZE = 200
DEFAULT_PAUSE = 0.2
CLOSED_TEXT = 'Replaced by the screening module'
REOPENED_TEXT = 'Reopened: the screening module change was undone'


def open_legacy_todos():
    return ToDo.objects.filter(colon_cancer__isnull=False, accomplished=False)


def _ensure_undo_table():
    quoted = connection.ops.quote_name(UNDO_TABLE)
    with connection.cursor() as cursor:
        # DDL commits implicitly on MySQL: deliberately outside any atomic block.
        cursor.execute(
            f'CREATE TABLE IF NOT EXISTS {quoted} ('
            'todo_id BIGINT NOT NULL PRIMARY KEY, '
            'closed_at DATETIME(6) NOT NULL'
            ') ENGINE=InnoDB'
        )


def close_todos(ids, author=None, progress=None, pause=0.0):
    """Close `ids` (each still open and still an old colon todo). -> closed."""
    _ensure_undo_table()
    undo = connection.ops.quote_name(UNDO_TABLE)
    closed = 0
    for start in range(0, len(ids), BATCH_SIZE):
        batch = ids[start:start + BATCH_SIZE]
        now = timezone.now()
        with transaction.atomic(), connection.cursor() as cursor:
            rows = list(open_legacy_todos().select_for_update().filter(id__in=batch)
                        .values_list('id', 'patient_id'))
            todo_ids = [i for i, _ in rows]
            if todo_ids:
                ToDo.objects.filter(id__in=todo_ids).update(accomplished=True, accomplished_at=now)
                TodoActivity.objects.bulk_create(
                    [TodoActivity(todo_id=i, author=author, activity=CLOSED_TEXT) for i in todo_ids])
                stamp = connection.ops.adapt_datetimefield_value(now)
                cursor.executemany(
                    f'INSERT INTO {undo} (todo_id, closed_at) VALUES (%s, %s) '
                    f'ON DUPLICATE KEY UPDATE closed_at = VALUES(closed_at)',
                    [(i, stamp) for i in todo_ids])
            closed += len(todo_ids)
        touch_patient_stamps(p for _, p in rows)
        if progress:
            progress(closed, len(ids))
        if pause:
            time.sleep(pause)
    return closed


def reopen_todos(author=None, progress=None):
    """Reopen what `close_todos` closed, if nobody has changed it since.
    -> (reopened, left alone)."""
    if UNDO_TABLE not in connection.introspection.table_names():
        raise CommandError(f'Nothing to roll back: table {UNDO_TABLE} does not exist.')
    undo = connection.ops.quote_name(UNDO_TABLE)
    todo_table = connection.ops.quote_name(ToDo._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT todo_id FROM {undo} ORDER BY todo_id')
        ids = [row[0] for row in cursor.fetchall()]
    reopened, left = 0, 0
    for start in range(0, len(ids), BATCH_SIZE):
        chunk = ids[start:start + BATCH_SIZE]
        marks = ', '.join(['%s'] * len(chunk))
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                f'SELECT t.id, t.patient_id FROM {todo_table} t JOIN {undo} u ON u.todo_id = t.id '
                f'WHERE t.id IN ({marks}) AND t.accomplished = 1 AND t.accomplished_at = u.closed_at '
                f'FOR UPDATE', chunk)
            rows = cursor.fetchall()
            todo_ids = [r[0] for r in rows]
            if todo_ids:
                ToDo.objects.filter(id__in=todo_ids).update(accomplished=False, accomplished_at=None)
                TodoActivity.objects.bulk_create(
                    [TodoActivity(todo_id=i, author=author, activity=REOPENED_TEXT) for i in todo_ids])
                cursor.execute(f'DELETE FROM {undo} WHERE todo_id IN ({", ".join(["%s"] * len(todo_ids))})',
                               todo_ids)
            reopened += len(todo_ids)
            left += len(chunk) - len(todo_ids)
        touch_patient_stamps(r[1] for r in rows)
        if progress:
            progress(reopened, len(ids))
    return reopened, left


class Command(BaseCommand):
    help = "Close the old colon module's open todos with an Activity row (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Close them. Without it, report only.')
        parser.add_argument('--author', metavar='USERNAME',
                            help='Staff member the Activity rows name (optional).')
        parser.add_argument('--limit', type=int, default=None, metavar='N',
                            help='With --apply: only the first N todos by id (a canary slice).')
        parser.add_argument('--rollback', action='store_true',
                            help=f'Reopen what was closed (recorded in {UNDO_TABLE}).')
        parser.add_argument('--pause', type=float, default=DEFAULT_PAUSE, metavar='SECONDS',
                            help=f'Sleep between batches (default {DEFAULT_PAUSE}).')

    def line(self, label, value):
        self.stdout.write(f'{label:<36}: {value}')

    def handle(self, *args, **options):
        author = self._author(options.get('author'))
        if options['rollback']:
            if options['apply']:
                raise CommandError('--rollback and --apply are exclusive.')
            reopened, left = reopen_todos(author)
            self.stdout.write('=== Old colon todos: ROLLBACK ===')
            self.line('todos reopened', reopened)
            self.line('changed since, left alone', left)
            _LOGGER.info(json.dumps({'event': 'legacy_colon_todos_reopened', 'reopened': reopened, 'left': left}))
            return

        todos = open_legacy_todos()
        rows = list(todos.order_by('id').values_list('id', 'todo', 'due_date', 'patient_id'))
        now = timezone.now()
        titles = Counter((title or '').strip().lower() for _, title, _, _ in rows)
        self.stdout.write('=== Old colon todos ===')
        self.line('mode', 'APPLY' if options['apply'] else 'dry-run')
        self.line('open todos linked to the old module', len(rows))
        self.line('patients', len({p for _, _, _, p in rows}))
        self.line('with a due date still ahead', sum(1 for _, _, due, _ in rows if due and due > now))
        self.line('with no due date', sum(1 for _, _, due, _ in rows if due is None))
        self.stdout.write('by title:')
        for title, n in titles.most_common(25):
            self.stdout.write(f'  {n:>5}  {title or "(blank)"}')
        if len(titles) > 25:
            self.stdout.write(f'  ...and {len(titles) - 25} other titles')
        if not options['apply']:
            self.stdout.write('Dry run - nothing written. Use --apply at launch.')
            return
        if not rules.enabled():
            raise CommandError('The screening module is off (SCREENING_ENABLED): these todos are still the only '
                               'colon reminders. Switch it on first; this runs at launch.')
        ids = [i for i, _, _, _ in rows]
        if options['limit'] is not None:
            ids = ids[:max(0, options['limit'])]
            self.stdout.write(f"--limit {options['limit']}: closing the first {len(ids)} only.")
        started = time.monotonic()
        closed = close_todos(ids, author, self._progress(started), options['pause'])
        self.line('todos closed', closed)
        self.line('changed since the plan (left alone)', len(ids) - closed)
        self.line('undo record', f'{UNDO_TABLE} (--rollback reopens them)')
        _LOGGER.info(json.dumps({'event': 'legacy_colon_todos_closed', 'closed': closed, 'planned': len(ids)}))

    def _author(self, username):
        if not username:
            return None
        author = User.objects.filter(username=username, profile__role__in=(
            'physician', 'mid-level', 'nurse', 'secretary', 'admin')).first()
        if author is None:
            raise CommandError(f'No staff member with the username {username!r}.')
        return author

    def _progress(self, started):
        def report(done, total):
            self.stdout.write(f'  ...{done}/{total} ({time.monotonic() - started:.0f}s)')
        return report
