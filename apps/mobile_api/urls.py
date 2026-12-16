from django.urls import re_path as url
from . import views
from . import fax_review
from . import document_edit
from . import check_in
from . import office
from . import waiting_faxes
from . import chart_fax
from . import offline_copy
from . import screening
from . import common_problems
from . import registration
from . import document_undo
from . import code_status

urlpatterns = [
    url(r'^healthz/?$', views.mobile_healthz),
    # Staff-session-only user creation (macOS Add User flow). See the
    # role-gating policy in mobile_register before touching.
    url(r'^register/$', views.mobile_register),
    url(r'^login/$', views.mobile_login),
    url(r'^change-password/$', views.mobile_change_password),
    url(r'^staff-set-password/$', views.mobile_staff_set_password),
    url(r'^toggle-patient-active/$', views.mobile_toggle_patient_active),
    url(r'^patients/$', views.mobile_patients),
    url(r'^team/$', views.mobile_team),
    url(r'^team/assignments/$', views.mobile_team_assignments),
    url(r'^team/assign/$', views.mobile_team_assign),
    url(r'^team/unassign/$', views.mobile_team_unassign),
    url(r'^patient/(?P<patient_id>\d+)/full$', views.mobile_patient_full),
    # Check-mode poll: cheap "did anything change since <cursor>" stamp read.
    url(r'^patient/(?P<patient_id>\d+)/changed$', views.mobile_patient_changed),
    url(r'^media/encounter/(?P<encounter_id>\d+)/audio$', views.mobile_encounter_audio),
    url(r'^media/document/(?P<document_id>\d+)/file$', views.mobile_document_file),
    url(r'^media/image/(?P<image_id>\d+)$', views.mobile_image_file),
    url(r'^media/signature/(?P<user_id>\d+)$', views.mobile_signature_file),
    url(r'^media/portrait/(?P<user_id>\d+)$', check_in.mobile_portrait_file),
    # A new profile photo from the app's Settings (2026-11-21): self, or an
    # admin for anyone; the photo it replaces is kept (PortraitHistory).
    url(r'^user/(?P<user_id>\d+)/portrait$', check_in.mobile_user_portrait_upload),
    # Check-in iPads (2026-11-17). The kiosk routes authenticate by device
    # token, never by session; see apps/mobile_api/check_in.py.
    url(r'^checkin/kiosk/pair$', check_in.kiosk_pair),
    url(r'^checkin/kiosk/current$', check_in.kiosk_current),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/verify$', check_in.kiosk_verify),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/photo$', check_in.kiosk_photo),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/submit$', check_in.kiosk_submit),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/abandon$', check_in.kiosk_abandon),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/pause$', check_in.kiosk_pause),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/resume$', check_in.kiosk_resume),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/draft$', check_in.kiosk_draft),
    url(r'^checkin/kiosk/session/(?P<session_id>\d+)/drawing/(?P<field_key>[a-z0-9_]+)$', check_in.kiosk_drawing),
    url(r'^checkin/devices$', check_in.mobile_check_in_devices),
    url(r'^checkin/form-questions$', check_in.mobile_check_in_form_questions),
    url(r'^checkin/device/(?P<device_id>\d+)/pairing-code$', check_in.mobile_check_in_device_pairing_code),
    url(r'^checkin/device/(?P<device_id>\d+)/remove$', check_in.mobile_check_in_device_remove),
    url(r'^patient/(?P<patient_id>\d+)/checkin$', check_in.mobile_check_in_send),
    url(r'^checkin/sessions$', check_in.mobile_check_in_sessions),
    url(r'^checkin/session/(?P<session_id>\d+)/cancel$', check_in.mobile_check_in_cancel),
    url(r'^checkin/session/(?P<session_id>\d+)/pause$', check_in.mobile_check_in_pause),
    url(r'^checkin/session/(?P<session_id>\d+)/resume$', check_in.mobile_check_in_resume),
    url(r'^checkin/session/(?P<session_id>\d+)/file-unfinished$', check_in.mobile_check_in_file_unfinished),
    url(r'^checkin/session/(?P<session_id>\d+)/photo$', check_in.mobile_check_in_photo),
    url(r'^checkin/session/(?P<session_id>\d+)/apply$', check_in.mobile_check_in_apply),
    url(r'^checkin/session/(?P<session_id>\d+)/results$', check_in.mobile_check_in_results),
    url(r'^checkin/session/(?P<session_id>\d+)/drawing/(?P<field_key>[a-z0-9_]+)$', check_in.mobile_check_in_drawing),
    # Registration on the check-in iPad (2026-12-03); see apps/mobile_api/registration.py.
    url(r'^patient/(?P<patient_id>\d+)/registration$', registration.mobile_registration),
    url(r'^patient/(?P<patient_id>\d+)/registration/revoke$', registration.mobile_registration_revoke),
    url(r'^patient/(?P<patient_id>\d+)/registration/paper$', registration.mobile_registration_paper),
    url(r'^patient/(?P<patient_id>\d+)/registration/openemr$', registration.mobile_registration_openemr),
    url(r'^patient/(?P<patient_id>\d+)/registration/conflict/(?P<item_id>\d+)$',
        registration.mobile_registration_conflict),
    url(r'^patient/(?P<patient_id>\d+)/registration/edit$', registration.mobile_registration_edit),
    url(r'^registration/changes$', registration.mobile_registration_changes),
    url(r'^registration/blank$', registration.mobile_registration_blank),
    # User profile self-update (mirrors macOS AuthService.updateUserProfile)
    # + signature upload (multipart, self-only).
    url(r'^user/(?P<user_id>\d+)/update/$', views.mobile_update_user),
    url(r'^user/(?P<user_id>\d+)/signature/upload$', views.mobile_upload_signature),
    url(r'^patient/(?P<patient_id>\d+)/encounter/upload-audio$', views.mobile_upload_encounter_audio),
    url(r'^patient/(?P<patient_id>\d+)/encounter$', views.mobile_create_encounter),
    url(r'^patient/(?P<patient_id>\d+)/encounter/(?P<encounter_id>\d+)$', views.mobile_update_encounter),
    url(r'^patient/(?P<patient_id>\d+)/document/upload$', views.mobile_upload_document),
    # PR-4 Document delete + link CRUD (URL-coordinate identity)
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)$', views.mobile_delete_document),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/link/problem/(?P<problem_id>\d+)$', views.mobile_document_problem_link),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/link/todo/(?P<todo_id>\d+)$', views.mobile_document_todo_link),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/link/problem/(?P<problem_id>\d+)$', views.mobile_todo_problem_link),
    # Document labels (2026-09-08). POST attaches by NAME (the canonical row is
    # resolved server-side); DELETE detaches by the label's id, which the client
    # already holds from the pull.
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/label$', views.mobile_document_label),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/label/(?P<label_id>\d+)$', views.mobile_document_label),
    # Document full-text index (2026-08-17). Extraction is client-side; these
    # two make the result shared, so a document is OCR'd once for the clinic
    # rather than once per Mac per chart. Text is deliberately absent from
    # patient_full — see emr.Document.extracted_text.
    url(r'^patient/(?P<patient_id>\d+)/document-texts$', views.mobile_patient_document_texts),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/text$', views.mobile_document_text),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/edit$', document_edit.mobile_document_edit),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/edits$', document_edit.mobile_document_edits),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/before-edits$', document_edit.mobile_document_before_edits),
    url(r'^patient/(?P<patient_id>\d+)/document/(?P<document_id>\d+)/restore$', document_edit.mobile_document_restore),
    # PR-5 (2026-06-11) Shared unassigned documents pool (per-team).
    url(r'^team/(?P<team_id>\d+)/unassigned-document/upload$', views.mobile_upload_unassigned_document),
    url(r'^team/unassigned-documents/list$', views.mobile_unassigned_documents_list),
    url(r'^team/unassigned-document/(?P<document_id>\d+)/claim$', views.mobile_unassigned_document_claim),
    url(r'^team/unassigned-document/(?P<document_id>\d+)/claim-heartbeat$', views.mobile_unassigned_document_claim_heartbeat),
    url(r'^team/unassigned-document/(?P<document_id>\d+)/release$', views.mobile_unassigned_document_release),
    url(r'^team/unassigned-document/(?P<document_id>\d+)/assign$', views.mobile_unassigned_document_assign),
    url(r'^team/unassigned-document/(?P<document_id>\d+)$', views.mobile_unassigned_document_delete),
    # Problem images (PR-2)
    url(r'^patient/(?P<patient_id>\d+)/problem/(?P<problem_id>\d+)/image$', views.mobile_upload_problem_image),
    url(r'^patient/(?P<patient_id>\d+)/image/(?P<image_id>\d+)$', views.mobile_delete_problem_image),
    url(r'^patient/(?P<patient_id>\d+)/my-story/(?P<component_id>\d+)/entry$', views.mobile_save_my_story_entry),
    # Code status (2026-12-15): the card on the wellness review and in My Story
    url(r'^patient/(?P<patient_id>\d+)/code-status$', code_status.mobile_code_status),
    url(r'^patient/(?P<patient_id>\d+)/code-status/discussed$', code_status.mobile_code_status_discussed),
    url(r'^patient/(?P<patient_id>\d+)/code-status/change$', code_status.mobile_code_status_change),
    # Problem CRUD
    url(r'^patient/(?P<patient_id>\d+)/problem$', views.mobile_create_problem),
    url(r'^patient/(?P<patient_id>\d+)/problem/(?P<problem_id>\d+)$', views.mobile_update_problem),
    url(r'^patient/(?P<patient_id>\d+)/problem/(?P<problem_id>\d+)/note$', views.mobile_create_problem_note),
    url(r'^patient/(?P<patient_id>\d+)/problem/(?P<problem_id>\d+)/note/(?P<note_id>\d+)$', views.mobile_update_problem_note),
    url(r'^patient/(?P<patient_id>\d+)/problem/(?P<problem_id>\d+)/label$', views.mobile_create_problem_label),
    url(r'^patient/(?P<patient_id>\d+)/problem/(?P<problem_id>\d+)/authenticate$', views.mobile_authenticate_problem),
    url(r'^patient/(?P<patient_id>\d+)/problem-order$', views.mobile_problem_order),
    url(r'^patient/(?P<patient_id>\d+)/problem/relationship$', views.mobile_create_problem_relationship),
    url(r'^patient/(?P<patient_id>\d+)/problem/relationship/(?P<relationship_id>\d+)$', views.mobile_delete_problem_relationship),
    # Todo CRUD
    url(r'^patient/(?P<patient_id>\d+)/todo$', views.mobile_create_todo),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)$', views.mobile_update_todo),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/log-print$', views.mobile_log_todo_print),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/log-download$', views.mobile_log_todo_download),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/comment$', views.mobile_create_todo_comment),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/comment/(?P<comment_id>\d+)$', views.mobile_update_todo_comment),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/label$', views.mobile_create_todo_label),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/label/(?P<label_id>\d+)$', views.mobile_remove_todo_label),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/member$', views.mobile_add_todo_member),
    url(r'^patient/(?P<patient_id>\d+)/todo/(?P<todo_id>\d+)/member/(?P<user_id>\d+)$', views.mobile_remove_todo_member),
    url(r'^patient/(?P<patient_id>\d+)/tagged-todo/(?P<tagged_id>\d+)/viewed$', views.mobile_mark_tagged_todo_viewed),
    # Observation values
    url(r'^patient/(?P<patient_id>\d+)/observation/component/(?P<component_id>\d+)/value$', views.mobile_create_observation_value),
    url(r'^patient/(?P<patient_id>\d+)/observation/value/(?P<value_id>\d+)$', views.mobile_update_observation_value),
    # Observation parent: get-or-create (Wave 2 stranded-vitals fix),
    # comments/"note" update, pins
    url(r'^patient/(?P<patient_id>\d+)/observation$', views.mobile_create_observation),
    url(r'^patient/(?P<patient_id>\d+)/observation/(?P<observation_id>\d+)$', views.mobile_update_observation),
    url(r'^patient/(?P<patient_id>\d+)/observation/(?P<observation_id>\d+)/pin/(?P<problem_id>\d+)$', views.mobile_observation_pin),
    # Edited/deleted readings, from ObservationValueAudit (read-only)
    url(r'^patient/(?P<patient_id>\d+)/observation-audit$', views.mobile_observation_value_audit),
    # Suggested todos: what the calling physician usually orders on this kind
    # of problem (read-only; emr.todo_suggestions)
    url(r'^patient/(?P<patient_id>\d+)/problem/(?P<problem_id>\d+)/todo-suggestions$',
        views.mobile_todo_suggestions),
    # The screening module on Fit and well (2026-11-30): the six screenings
    # with their status, and staff's decisions. Off unless SCREENING_ENABLED.
    # See apps/mobile_api/screening.py.
    url(r'^patient/(?P<patient_id>\d+)/screenings$', screening.mobile_patient_screenings),
    url(r'^patient/(?P<patient_id>\d+)/smoking-history$', screening.mobile_smoking_history),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/event$', screening.mobile_screening_record),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/declined$', screening.mobile_screening_declined),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/not-appropriate$',
        screening.mobile_screening_not_appropriate),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/plan$', screening.mobile_screening_plan),
    url(r'^patient/(?P<patient_id>\d+)/screening-risk-review$', screening.mobile_screening_risk_review),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/todo$', screening.mobile_screening_todo),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/note$', screening.mobile_screening_note),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/ordered$', screening.mobile_screening_ordered),
    url(r'^patient/(?P<patient_id>\d+)/screening-event/(?P<event_id>\d+)/document$',
        screening.mobile_screening_event_document),
    # Requests for outside study reports by fax (2026-12-03). Off unless
    # RECORDS_REQUESTS_ENABLED. See apps/emr/records_requests.py.
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/records-request$',
        screening.mobile_screening_records_request),
    url(r'^patient/(?P<patient_id>\d+)/screening/(?P<screening>\w+)/records-request/no-record$',
        screening.mobile_screening_records_no_record),
    # Label catalog
    url(r'^labels/$', views.mobile_create_label),
    url(r'^labels/(?P<label_id>\d+)$', views.mobile_update_label),
    # Untranscribed encounters, cross-patient: drives Settings -> Transcribe.
    # Own recordings only; read-only.
    url(r'^encounters/untranscribed$', views.mobile_untranscribed_encounters),
    # Transcripts by encounter id, so a Mac can fill in local rows the bulk
    # pass transcribed server-side. Read-only.
    url(r'^encounters/transcripts$', views.mobile_encounter_transcripts),
    # Word timing: the visits still to time, the result of timing one, and
    # timings by encounter id so a Mac can keep its own copy.
    url(r'^encounters/untimed$', views.mobile_untimed_encounters),
    url(r'^patient/(?P<patient_id>\d+)/encounter/(?P<encounter_id>\d+)/transcript-timing$',
        views.mobile_encounter_transcript_timing),
    url(r'^encounters/transcript-timings$', views.mobile_encounter_transcript_timings),
    # Chart search feed: the charts this login may search with when each
    # last changed, and one chart's searchable text. Read-only.
    url(r'^search/charts$', views.mobile_search_charts),
    url(r'^patient/(?P<patient_id>\d+)/search-text$', views.mobile_patient_search_text),
    # Which OpenEMR chart this patient is: read by ⌃O, written only after a
    # clinician confirms the match (emr.OpenEMRPatientLink).
    url(r'^patient/(?P<patient_id>\d+)/openemr-link$', views.mobile_openemr_patient_link),
    # Tagged todos (cross-patient)
    url(r'^my-tagged-todos/$', views.mobile_my_tagged_todos),
    # Analytics
    url(r'^events/batch/$', views.mobile_batch_events),
    # Fax (RingCentral): the practice's recipient directory, sending a
    # requisition, and the sender's recent transmissions.
    url(r'^fax/recipients$', views.mobile_fax_recipients),
    url(r'^fax/recipient/(?P<recipient_id>\d+)$', views.mobile_fax_recipient),
    # Fax sets (2026-11-25): named groups of directory entries.
    url(r'^fax/sets$', views.mobile_fax_sets),
    url(r'^fax/set/(?P<set_id>\d+)$', views.mobile_fax_set),
    url(r'^fax/import-candidates$', views.mobile_fax_import_candidates),
    url(r'^fax/import$', views.mobile_fax_import),
    url(r'^fax/transmissions$', views.mobile_fax_transmissions),
    url(r'^fax/inbox/check$', views.mobile_fax_inbox_check),
    # Waiting faxes on the chart (2026-11-18): Macs read pool documents in
    # the background; a chart lists the ones probably for its patient.
    url(r'^inbox/read-next$', waiting_faxes.mobile_inbox_read_next),
    url(r'^inbox/document/(?P<document_id>\d+)/read$', waiting_faxes.mobile_inbox_read),
    url(r'^patient/(?P<patient_id>\d+)/waiting-faxes$', waiting_faxes.mobile_patient_waiting_faxes),
    url(r'^patient/(?P<patient_id>\d+)/waiting-faxes/(?P<document_id>\d+)/not-this-patient$',
        waiting_faxes.mobile_patient_waiting_fax_dismiss),
    url(r'^patient/(?P<patient_id>\d+)/fax/requisition$', views.mobile_fax_requisition),
    # Preparing and approving documents (emr.DocumentReview): the lists, a
    # chart's reviews, and each step. See apps/mobile_api/fax_review.py.
    url(r'^fax/reviews$', fax_review.mobile_fax_reviews),
    url(r'^patient/(?P<patient_id>\d+)/document-reviews$', fax_review.mobile_patient_document_reviews),
    url(r'^fax/review/(?P<document_id>\d+)$', fax_review.mobile_fax_review),
    url(r'^fax/review/(?P<document_id>\d+)/ready$', fax_review.mobile_fax_review_ready),
    url(r'^fax/review/(?P<document_id>\d+)/file$', fax_review.mobile_fax_review_file),
    url(r'^fax/review/(?P<document_id>\d+)/later$', fax_review.mobile_fax_review_later),
    url(r'^fax/review/(?P<document_id>\d+)/send-back$', fax_review.mobile_fax_review_send_back),
    url(r'^fax/review/(?P<document_id>\d+)/approve$', fax_review.mobile_fax_review_approve),
    # Undo for the caller's last deleted PDF (2026-12-05).
    url(r'^document/undo-delete$', document_undo.mobile_document_undo_delete),
    url(r'^fax/review/(?P<document_id>\d+)/set-aside$', fax_review.mobile_fax_review_set_aside),
    url(r'^fax/review/(?P<document_id>\d+)/restore$', fax_review.mobile_fax_review_restore),
    url(r'^fax/review/(?P<document_id>\d+)/pages$', fax_review.mobile_fax_review_pages),
    url(r'^fax/review/(?P<document_id>\d+)/original$', fax_review.mobile_fax_review_original),
    # The Office list (2026-11-18): documents that belong on no chart. Replaces
    # the fax review's set aside / do it later. See apps/mobile_api/office.py.
    url(r'^office/documents$', office.mobile_office_documents),
    url(r'^office/documents/upload$', office.mobile_office_upload),
    url(r'^office/documents/from-chart$', office.mobile_office_from_chart),
    # Faxing chart documents (2026-11-18): one or several, one fax.
    url(r'^patient/(?P<patient_id>\d+)/fax/documents$', chart_fax.mobile_fax_chart_documents),
    url(r'^office/document/(?P<document_id>\d+)$', office.mobile_office_document),
    url(r'^office/document/(?P<document_id>\d+)/move-in$', office.mobile_office_move_in),
    url(r'^office/document/(?P<document_id>\d+)/to-unassigned$', office.mobile_office_to_unassigned),
    url(r'^office/document/(?P<document_id>\d+)/to-chart$', office.mobile_office_to_chart),
    url(r'^office/document/(?P<document_id>\d+)/hand$', office.mobile_office_hand),
    url(r'^office/document/(?P<document_id>\d+)/handoff/seen$', office.mobile_office_handoff_seen),
    url(r'^office/document/(?P<document_id>\d+)/handoff/done$', office.mobile_office_handoff_done),
    url(r'^office/document/(?P<document_id>\d+)/handoff/(?P<user_id>\d+)$', office.mobile_office_handoff_remove),
    url(r'^office/document/(?P<document_id>\d+)/edit$', office.mobile_office_edit),
    url(r'^office/document/(?P<document_id>\d+)/restore$', office.mobile_office_restore),
    url(r'^office/document/(?P<document_id>\d+)/edits$', office.mobile_office_edits),
    url(r'^office/document/(?P<document_id>\d+)/before-edits$', office.mobile_office_before_edits),
    url(r'^office/document/(?P<document_id>\d+)/fax$', office.mobile_office_fax),
    # The full copy each clinic Mac keeps (2026-11-22): which charts and
    # files it holds, and signed URLs for the files. Read-only, staff only.
    url(r'^offline/charts$', offline_copy.mobile_offline_charts),
    url(r'^offline/files$', offline_copy.mobile_offline_files),
    url(r'^offline/file-urls$', offline_copy.mobile_offline_file_urls),
    # Common problems, kept for quick adding (2026-12-15): the same rows on
    # every Mac. Practice data, not chart data.
    url(r'^common-problems$', common_problems.mobile_common_problems),
    url(r'^common-problem/(?P<common_problem_id>\d+)$', common_problems.mobile_common_problem),
    # Error reporting
    url(r'^errors/batch/$', views.mobile_batch_errors),
    # Terminology mapping
    url(r'^mapping/snomed-to-icd/$', views.get_snomed_to_icd10),
]
