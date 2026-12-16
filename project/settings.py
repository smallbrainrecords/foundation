"""
Copyright (c) Small Brain Records 2014-2018 Kevin Perdue, James Ryan with contributors Timothy Clemens and Dinh Ngoc Anh

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>
"""

import os
import sys
import environ

import MySQLdb

# Initialize environment variables
env = environ.Env(
    DEBUG=(bool, False)
)
# Read from .env file if it exists
environ.Env.read_env(env_file=os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env_local'))

# Django settings for emr project.

DEBUG = env('DEBUG', default=True)  # Never set 'DEBUG = True' in production environment
COMPRESS_ENABLED = True

# toggle experimental features
VOICE_CONTROL = False
SYNCING = False

# Suggested todos on the app's problem page (emr.todo_suggestions). With this
# off the endpoint answers every request with an empty list, so setting the
# environment variable TODO_SUGGESTIONS_ENABLED=false on the service switches
# the feature off on every Mac without an app update.
TODO_SUGGESTIONS_ENABLED = env.bool('TODO_SUGGESTIONS_ENABLED', default=True)

# Faxes the clinic line receives, imported from RingCentral into a team's
# unassigned pool (emr.inbound_fax, 2026-11-16). OFF unless all three are
# set, so deploying the code changes nothing: INBOUND_FAX_ENABLED=true, the
# physician whose team pool receives them (INBOUND_FAX_TEAM_ID), and the
# moment from which faxes are imported (INBOUND_FAX_START, ISO 8601 with a
# time zone) — faxes received before it were handled the old way and are
# never imported. Setting INBOUND_FAX_ENABLED=false stops every import with
# no app update.
INBOUND_FAX_ENABLED = env.bool('INBOUND_FAX_ENABLED', default=False)
INBOUND_FAX_TEAM_ID = env.int('INBOUND_FAX_TEAM_ID', default=0)
INBOUND_FAX_START = env.str('INBOUND_FAX_START', default='')
# Once a fax is stored, the scheduled import job moves it to RingCentral's
# Deleted folder (owner, 2026-11-18). Needs the RingCentral app's
# EditMessages permission; INBOUND_FAX_DELETE_IMPORTED=false on the job stops it.
INBOUND_FAX_DELETE_IMPORTED = env.bool('INBOUND_FAX_DELETE_IMPORTED', default=True)

# Waiting faxes on the chart (apps.mobile_api.waiting_faxes, 2026-11-18): staff
# Macs read pool documents in the background and a chart lists the ones
# probably for its patient. False quiets every Mac with no app update.
WAITING_FAXES_ENABLED = env.bool('WAITING_FAXES_ENABLED', default=True)

# Preparing and approving documents (apps.mobile_api.fax_review, 2026-11-17):
# staff prepare each fax from the pool and the physician approves it. With
# this off the review list answers `enabled: false` and every review write
# is refused, so FAX_REVIEW_ENABLED=false on the service puts every Mac back
# on plain assign with no app update. Nothing reaches these routes until an
# app build that has them is in use.
FAX_REVIEW_ENABLED = env.bool('FAX_REVIEW_ENABLED', default=True)

# Staff may file a fax straight to the chart without the physician's approval
# (owner decision 2026-11-17: staff decide, fax by fax, whatever its type).
# FAX_STAFF_FILE_ENABLED=false on the service takes that choice away again
# with no app update: the prepare sheet stops offering "File to chart" and
# every fax goes to the physician.
FAX_STAFF_FILE_ENABLED = env.bool('FAX_STAFF_FILE_ENABLED', default=True)

# Fax sets (2026-11-25): named groups of directory entries one fax can go to
# at once. With this off the fax directory answers without `sets` and the set
# routes refuse, so FAX_SETS_ENABLED=false on the service stops every Mac
# showing sets with no app update. Sending to several numbers needs no switch:
# the app sends one fax per number through the ordinary routes.
FAX_SETS_ENABLED = env.bool('FAX_SETS_ENABLED', default=True)

# Editing a chart document's PDF in the app (apps.mobile_api.document_edit,
# 2026-11-17): text and the editor's own signature, burned in on the Mac.
# DOCUMENT_EDIT_ENABLED=false refuses every save with no app update; the edit
# history stays readable.
DOCUMENT_EDIT_ENABLED = env.bool('DOCUMENT_EDIT_ENABLED', default=True)

# The full copy each clinic Mac keeps (apps.mobile_api.offline_copy,
# 2026-11-22). False makes every Mac stop filling it and go back to loading
# each chart as it is opened, with no app update.
OFFLINE_COPY_ENABLED = env.bool('OFFLINE_COPY_ENABLED', default=True)

# The screening module on Fit and well (emr.screening, apps.mobile_api.screening;
# SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part B, 2026-11-30). OFF unless
# set, so deploying the code changes nothing: the screening routes answer
# `enabled: false` (the list) or 503 (every write), and check-in answers are not
# turned into screening events (`screening_from_check_ins` converts them later).
# SCREENING_ENABLED=true on the service switches it on; false again quiets every
# Mac with no app update.
SCREENING_ENABLED = env.bool('SCREENING_ENABLED', default=False)

# The day the screening module went live (ISO date, '' = not launched). The
# nightly job (`make_screening_todos`) makes a todo only for a screening whose
# 30-day window opens on or after this day, so switching the module on never
# sends a crowd of todos for screenings already overdue (SBR1 plan, "Going
# live without a backfill"). Set it with SCREENING_ENABLED, on the service and
# on the job alike.
SCREENING_LAUNCHED_ON = env.str('SCREENING_LAUNCHED_ON', default='')

# Requests for outside study reports by fax (emr.records_requests; SBR1
# PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md, 2026-12-03). OFF unless set: the
# screening list carries no records section, "Request report" answers 503
# `records_requests_disabled`, and `send_records_requests --apply` refuses.
# Needs SCREENING_ENABLED too. Set it on the service and on the job alike.
# The diabetic eye exam (rules version 2, 2026-12-03): listed for patients
# with diabetes, written to and acted on only while this is on (and
# SCREENING_ENABLED). Its todos count "newly due" from its own launch day;
# unset, the nightly job makes none. Set both on the service and the job.
SCREENING_DIABETIC_EYE_ENABLED = env.bool('SCREENING_DIABETIC_EYE_ENABLED', default=False)
SCREENING_DIABETIC_EYE_LAUNCHED_ON = env('SCREENING_DIABETIC_EYE_LAUNCHED_ON', default='')
# Prostate cancer screening (rules version 3, 2026-12-07): a shared decision,
# listed and written to only while this is on (and SCREENING_ENABLED). The
# nightly job never makes its todo, so it needs no launch day.
SCREENING_PROSTATE_ENABLED = env.bool('SCREENING_PROSTATE_ENABLED', default=False)

RECORDS_REQUESTS_ENABLED = env.bool('RECORDS_REQUESTS_ENABLED', default=False)

# The practice's one fax number (owner, 2026-12-03: "we only have the one fax
# number") lives in ONE place: `PRACTICE_INFO`'s `practice_fax` (below). The
# registration forms print it and a records request asks the report to be
# faxed to it (`emr.records_requests.reply_fax`). It was also a setting of its
# own, `PRACTICE_FAX_NUMBER`, until 2026-12-04; that setting is gone.
# "Where was it done?" on the Yearly physical (plan step 3). The places
# (`emr.check_in_physical.PLACES`) were confirmed by the owner 2026-12-03, so
# it is on by default; `CHECK_IN_ASK_WHERE=false` on the service turns it off.
# It also needs the screening module on (`SCREENING_ENABLED`).
CHECK_IN_ASK_WHERE = env.bool('CHECK_IN_ASK_WHERE', default=True)
# What matters most to the patient, asked on Check-in's first page and filed
# by itself (2026-12-10); `CHECK_IN_VALUE_ENABLED=false` takes it off.
CHECK_IN_VALUE_ENABLED = env.bool('CHECK_IN_VALUE_ENABLED', default=True)
# Code status (2026-12-15, SBR1 PLAN_CODE_STATUS_2026-12.md). The card and its
# routes; the question on the wellness forms; and the rule that only a
# physician, NP or PA changes it through the ordinary My Story route too.
# Switch that last one on only when every Mac runs the build with the card: an
# older build keeps showing an entry the server refused.
CODE_STATUS_ENABLED = env.bool('CODE_STATUS_ENABLED', default=True)
CHECK_IN_CODE_STATUS_ENABLED = env.bool('CHECK_IN_CODE_STATUS_ENABLED', default=True)
CODE_STATUS_STAFF_RULE = env.bool('CODE_STATUS_STAFF_RULE', default=False)
# A birth date one day from the chart's opens the form and is flagged for
# staff (2026-12-10); `CHECK_IN_DOB_ONE_DAY_OFF=false` refuses it again.
CHECK_IN_DOB_ONE_DAY_OFF = env.bool('CHECK_IN_DOB_ONE_DAY_OFF', default=True)
# Which fax directory entry each of those places is: "Corewell Health:12;Trinity Health:40"
# (semicolons, so gcloud's comma splitting leaves it whole). A place with no
# entry here is shown to staff, who pick where to ask.
CHECK_IN_PLACE_RECIPIENTS = env('CHECK_IN_PLACE_RECIPIENTS', default='')

# Registration on the check-in iPad (emr.registration, emr.registration_forms;
# SBR1 PLAN_REGISTRATION_FORMS_2026-12.md, 2026-12-03). OFF unless set: the
# registration forms are not offered, a send of one answers `unknown_form`, and
# the /registration routes answer `enabled: false` (reads) or 503 (writes).
REGISTRATION_FORMS_ENABLED = env.bool('REGISTRATION_FORMS_ENABLED', default=False)
# The teen's private page (ages 14-17) is a later phase: off unless set.
TEEN_PRIVATE_FORM_ENABLED = env.bool('TEEN_PRIVATE_FORM_ENABLED', default=False)
# Small Brain -> OpenEMR (the outbox, phase 5). OFF until OpenEMR is the live
# record: until then nothing is queued.
OPENEMR_SYNC_ENABLED = env.bool('OPENEMR_SYNC_ENABLED', default=False)
# OpenEMR -> Small Brain from the Mac (2026-12-04): a Mac signed in to OpenEMR
# brings a linked chart's address and insurance in on its own when the
# insurance-and-address form is ticked. ON unless set false: false quiets every
# Mac with no app update (the registration status reports it).
OPENEMR_AUTO_IMPORT_ENABLED = env.bool('OPENEMR_AUTO_IMPORT_ENABLED', default=True)
# What the forms say about the practice, as JSON. Kept on the server, never in
# this public repository. Keys (each optional; a missing one reads blank):
# practice_name, physician_name, office_hours, office_phone, after_hours_line,
# privacy_officer, privacy_phone, practice_address, practice_fax,
# npp_effective_date. Example:
#   PRACTICE_INFO='{"practice_name": "...", "office_phone": "(231) 555-0100"}'
PRACTICE_INFO = env.json('PRACTICE_INFO', default={})

# Per-patient access check on the mobile chart endpoint (mobile_patient_full).
# ON since 2026-11-22, after a month report-only with nobody it would have
# refused. PATIENT_FULL_ACCESS_ENFORCED=false on the service is the emergency
# off switch: refusals are then only logged (`patient_full_would_refuse`).
PATIENT_FULL_ACCESS_ENFORCED = env.bool('PATIENT_FULL_ACCESS_ENFORCED', default=True)

SECRET_KEY = env('SECRET_KEY', default="{~9@e\1VKr|zlM&vl5ZJTOqBX#b!Aa1cv;pN!J\H=cL=<48<|7r4s1Z!U")
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

os.environ["LANG"] = "en_US.UTF-8"
BASE_DIR = os.path.dirname(os.path.dirname(__file__))

APP_PATH = os.path.join(BASE_DIR, "apps")
sys.path.append(APP_PATH)

AUTH_PROFILE_MODULE = "account.UserProfile"

# Local time zone for this installation. Choices can be found here:
# http://en.wikipedia.org/wiki/List_of_tz_zones_by_name
# although not all choices may be available on all operating systems.
# In a Windows environment this must be set to your system time zone.
TIME_ZONE = "America/Detroit"

# Language code for this installation. All choices can be found here:
# http://www.i18nguy.com/unicode/language-identifiers.html
LANGUAGE_CODE = "en-us"

# If you set this to False, Django will make some optimizations so as not
# to load the internationalization machinery.
USE_I18N = True

# If you set this to False, Django will not format dates, numbers and
# calendars according to the current locale.
USE_L10N = True

# If you set this to False, Django will not use timezone-aware datetimes.
USE_TZ = True

# Absolute filesystem path to the directory that will hold user-uploaded files.
# Example: "/home/media/media.lawrence.com/media/"
MEDIA_ROOT = os.path.join(BASE_DIR, "media")

# URL that handles the media served from MEDIA_ROOT. Make sure to use a
# trailing slash.
# Examples: "http://media.lawrence.com/media/", "http://example.com/media/"
MEDIA_URL = "/media/"

# Absolute path to the directory static files should be collected to.
# Don't put anything in this directory yourself; store your static files
# in apps' "static/" subdirectories and in STATICFILES_DIRS.
# Example: "/home/media/media.lawrence.com/static/"
STATIC_ROOT = os.path.join(BASE_DIR, "static")

# URL prefix for static files.
# Example: "http://media.lawrence.com/static/"
STATIC_URL = "/static/"

# Additional locations of static files
STATICFILES_DIRS = (
    # os.path.join(BASE_DIR, 'staticdev'),
    # Put strings here, like "/home/html/static" or "C:/www/django/static".
    # Always use forward slashes, even on Windows.
    # Don't forget to use absolute paths, not relative paths.
)

# List of finder classes that know how to find static files in
# various locations.
STATICFILES_FINDERS = (
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
    "compressor.finders.CompressorFinder",
)

MIDDLEWARE = (
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "session_security.middleware.SessionSecurityMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "emr.middleware.AccessLogMiddleware",
)

ROOT_URLCONF = "project.urls"

# Python dotted path to the WSGI application used by Django's runserver.
# WSGI_APPLICATION = 'project.wsgi.application'

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "DIRS": [os.path.join(BASE_DIR, "templates")],
        "OPTIONS": {
            ""
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.i18n",
                "django.template.context_processors.media",
                "django.template.context_processors.static",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
            "debug": True,
        },
    }
]

INSTALLED_APPS = (
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.admin",
    "django.contrib.admindocs",
    "mptt",
    "compressor",
    "session_security",
    "raven.contrib.django.raven_compat",
    "django_crontab",
    'emr',
    'apps.analytics_app',
)

CRONJOBS = [
    ("0 0 * * *", "emr.cron.a1c_order_was_automatically_generated"),
    (
        "0 0 * * *",
        "emr.cron.physician_adds_the_same_data_to_the_same_problem_concept_id_more_than_3_times",
    ),
    (
        "0 0 * * *",
        "emr.cron.physician_adds_the_same_medication_to_the_same_problem_concept_id_more_than_3_times",
    ),
    ("0 0 * * *", "emr.cron.problem_relationship_auto_pinning_for_3_times_matched"),
]

AUTHENTICATION_BACKENDS = ("django.contrib.auth.backends.ModelBackend",)

SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_AGE = 28800  # 8 hours (full shift)
SESSION_SAVE_EVERY_REQUEST = True  # Reset timeout on every request
SESSION_SECURITY_WARN_AFTER = 28740
SESSION_SECURITY_EXPIRE_AFTER = 28800
SESSION_SECURITY_PASSIVE_URLS = ['/api/']

# CSRF_COOKIE_SECURE = False
CSRF_TRUSTED_ORIGINS = [
    "http://localhost:8000",
    "http://10.0.1.8:8000",
    "https://10.0.1.8:8000",
    "http://dev.smallbrainrecords.org",
    "https://dev.smallbrainrecords.org",
    "https://qa.smallbrainrecords.org",
    "https://smallbrainrecords.org",
    "https://sbr-backend-698480968754.us-central1.run.app",
    "https://smallbrain-api-439817011164.us-east5.run.app",
]
INTERNAL_IPS = ("127.0.0.1",)

SESSION_COOKIE_SECURE = env.bool('SESSION_COOKIE_SECURE', default=False)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

LOGIN_URL = "/u/login/"
LOGIN_REDIRECT_URL = "/"
LOGIN_ERROR_URL = "/login-error/"

# A sample logging configuration. The only tangible logging
# performed by this configuration is to send an email to
# the site admins on every HTTP 500 error when DEBUG=False.
# See http://docs.djangoproject.com/en/dev/topics/logging for
# more details on how to customize your logging configuration.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"require_debug_false": {"()": "django.utils.log.RequireDebugFalse"}},
    "formatters": {
        # Pass-through: mobile_batch_errors already encodes its payload as
        # a single JSON document via json.dumps, and Cloud Run's logging
        # agent auto-parses any stdout line that is valid JSON. Emitting
        # just `%(message)s` keeps that line intact end-to-end.
        "smallbrain_passthrough_json": {
            "format": "%(message)s",
        },
    },
    "handlers": {
        "null": {
            "level": "DEBUG",
            "class": "logging.NullHandler",
        },
        "mail_admins": {
            "level": "ERROR",
            "filters": ["require_debug_false"],
            "class": "django.utils.log.AdminEmailHandler",
        },
        "smallbrain_error_reporter_stdout": {
            "level": "ERROR",
            "class": "logging.StreamHandler",
            "formatter": "smallbrain_passthrough_json",
        },
        # INFO-level twin of the handler above for operational audit
        # loggers (profile_edits, unassigned_docs, future smallbrain.*).
        # Same pass-through formatter: the emit sites already json.dumps
        # a single-line payload that Cloud Run's agent auto-parses.
        "smallbrain_ops_stdout": {
            "level": "INFO",
            "class": "logging.StreamHandler",
            "formatter": "smallbrain_passthrough_json",
        },
    },
    "loggers": {
        "django.security.DisallowedHost": {
            "handlers": ["null"],
            "propagate": False,
        },
        "django.request": {
            "handlers": ["mail_admins"],
            "level": "ERROR",
            "propagate": True,
        },
        # Dedicated logger for iOS-relayed errors. `propagate: False` keeps
        # these out of the global mail_admins handler — they're already in
        # Cloud Logging and Cloud Error Reporting groups them automatically.
        "smallbrain.error_reporter": {
            "handlers": ["smallbrain_error_reporter_stdout"],
            "level": "ERROR",
            "propagate": False,
        },
        # Namespace catch-all for the operational audit loggers
        # (smallbrain.profile_edits, smallbrain.unassigned_docs, and any
        # future smallbrain.* logger). Without this entry their INFO
        # records inherited the root logger's WARNING threshold and were
        # silently dropped — the demographics/password audit trail never
        # reached Cloud Logging (found 2026-07-10 while verifying the
        # mutation-stamp fix). error_reporter above is a child of this
        # namespace but keeps its own handler and propagate: False, so
        # its records never double-emit through this one. Wiring is
        # locked by AuditLoggerWiringTests in apps.mobile_api.tests.
        "smallbrain": {
            "handlers": ["smallbrain_ops_stdout"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

SNOMEDCT: dict = {}

ALLOWED_HOSTS = ["*"]

# ###################################################################
# LOCAL SETTINGS FILE IS USED TO IMPORT SENSITIVE CONFIGURATION INFO.
# MODIFY THE INCLUDED TEMPLATE FOR YOUR OWN PARTICULAR ENVIRONMENT
# ###################################################################

# Database configuration via django-environ
# GCP Cloud SQL Connection String using the explicit GCP project 'projects/sbr1'
# Format: mysql://user:password@//cloudsql/projects/sbr1:region:instance/dbname
DATABASES = {
    'default': env.db(
        'DATABASE_URL', 
        default='mysql://root:@127.0.0.1:3306/andromeda_redacted'
    ),
    'default_read_uncommitted': env.db(
        'DATABASE_URL', 
        default='mysql://root:@127.0.0.1:3306/andromeda_redacted'
    ),
    'snomedict': env.db(
        'SNOMEDCT_DATABASE_URL',
        default='mysql://root:@127.0.0.1:3306/snomedct'
    )
}

# Apply read uncommitted mapping if the engine is mysql
if DATABASES['default_read_uncommitted']['ENGINE'] == 'django.db.backends.mysql':
    DATABASES['default_read_uncommitted']['OPTIONS'] = {'isolation_level': 'read uncommitted'}

# Static files / Media files for Google Cloud Storage
if env.bool('USE_CLOUD_STORAGE', default=False):
    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.gcloud.GoogleCloudStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
    GS_BUCKET_NAME = env('GS_BUCKET_NAME')
    GS_PROJECT_ID = env('GS_PROJECT_ID', default='openemr-493416')
    GS_QUERYSTRING_AUTH = True


try:
    from project.local_settings import *
except ImportError as e:
    pass


# --- Local dev: disable django-compressor (missing node_modules assets) ---
try:
    DEBUG
except NameError:
    DEBUG = False

if DEBUG:
    COMPRESS_ENABLED = False
