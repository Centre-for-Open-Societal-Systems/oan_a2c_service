"""Credit (A2C) farmer SMS queued through oan_messaging_service.

Nothing is dispatched here: the messaging app's own tests cover dispatch and polling. Each
test runs in a transaction that IntegrationTestCase rolls back.
"""

from datetime import UTC, datetime, timedelta
from unittest import mock

import frappe
from frappe.tests import IntegrationTestCase
from oan_messaging_service.sms import fits_one_sms

from oan_a2c.oan_messaging import events, notify
from oan_a2c.setup.notifications import NOTIFICATION_EVENTS

PHONE = "+251900000711"
APP = "APP-2026-91001"


def app_doc(**kw):
	base = {
		"doctype": "A2C Loan Application",
		"name": APP,
		"phone_number": PHONE,
		"language": "English",
		"bank": None,
		"stage_label": "Verified",
	}
	base.update(kw)
	return frappe._dict(base)


class VisitDoc(frappe._dict):
	"""A2C Visit Schedule stand-in with the one Document method the hooks use."""

	def has_value_changed(self, fieldname):
		return fieldname in self.get("changed", ())


def visit_doc(starts_in=timedelta(days=2), **kw):
	start = (datetime.now() + starts_in).replace(microsecond=0)
	base = {
		"doctype": "A2C Visit Schedule",
		"name": "VSCH-2026-91001",
		"lead": "LEAD-TEST",
		"visit_date": start.date().isoformat(),
		"visit_time": start.time().isoformat(),
		"meeting_location": "Kebele 01 office",
		"status": "Scheduled",
	}
	base.update(kw)
	return VisitDoc(base)


class TestFarmerSms(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		messaging_settings = {
			"enabled": 1,
			"base_url": "https://8028.example.invalid/sms-api/v1",
			"client_secret": "test-client-secret",
			"client_cert": "test-client-cert",
			"client_key": "test-client-key",
			"ca_cert": None,
			"telegram_api_url": None,
			"telegram_bot_token": None,
			"send_to_all_numbers": 1,
			"allowed_recipients": None,
			"callback_secret": None,
			"callback_secret_previous": None,
			"max_attempts": 3,
		}
		for target in ("oan_messaging_service.outbox.settings", "oan_messaging_service.api.settings"):
			patcher = mock.patch(target, return_value=messaging_settings)
			patcher.start()
			self.addCleanup(patcher.stop)
		real_get_value = frappe.db.get_value
		phone = mock.patch.object(
			frappe.db,
			"get_value",
			side_effect=lambda doctype, *a, **kw: (
				PHONE if doctype == "A2C Lead" else real_get_value(doctype, *a, **kw)
			),
		)
		phone.start()
		self.addCleanup(phone.stop)

	def msg(self, name):
		self.assertIsNotNone(name)
		return frappe.get_doc("SMS Log", name)

	def test_status_changes_queue_the_matching_farmer_event(self):
		cases = {
			("Rejected", "Rejected"): "application_rejected",
			("Disbursed", "Disbursed"): "loan_disbursed",
			("Disbursed", "Loan Closed"): "application_completed",
			("In Review", "Approved"): "application_approved",
			("In Review", "Verified"): "stage_changed",
		}
		for (status, stage), event in cases.items():
			m = self.msg(notify.notify_status_change(app_doc(), status, stage))
			self.assertEqual(
				(m.oan_event, m.oan_purpose, m.requested_numbers), (event, "transactional", PHONE)
			)
			self.assertEqual(m.oan_source_reference, f"a2c:{APP}:{event}")
			self.assertEqual((m.oan_reference_doctype, m.oan_reference_name), ("A2C Loan Application", APP))
			self.assertIn(APP, m.message)
		self.assertIsNone(notify.notify_status_change(app_doc(), "Draft", None))

	def test_stage_moves_on_a_closed_application_send_only_paid_out(self):
		for status, stage in (("Disbursed", "Loan Closed"), ("Rejected", "Appeal Noted")):
			self.assertIsNone(notify.notify_status_change(app_doc(), status, stage, status_changed=False))
		m = self.msg(notify.notify_status_change(app_doc(), "Disbursed", "Disbursed", status_changed=False))
		self.assertEqual(m.oan_event, "loan_disbursed")

	def test_paid_out_only_for_a_disbursed_stage(self):
		for label in (None, "", " disbursed "):
			self.assertEqual(events.event_for_transition("Disbursed", label), "loan_disbursed", label)
		for label in ("Approved", "Sanctioned", "Loan Closed"):
			self.assertEqual(events.event_for_transition("Disbursed", label), "application_completed", label)

	def test_submitted_event_without_a_bank_names_your_bank(self):
		m = self.msg(notify.notify_application(app_doc(), "application_submitted"))
		self.assertIn("sent to your bank", m.message)
		self.assertIsNone(m.oan_expires_at)

	def test_untranslated_language_falls_back_to_english(self):
		m = self.msg(notify.notify_application(app_doc(language="አማርኛ"), "stage_changed"))
		self.assertEqual(m.oan_language, "am")
		self.assertTrue(m.message.startswith("OAN Credit:"))

	def test_no_phone_no_message(self):
		self.assertIsNone(notify.notify_application(app_doc(phone_number=None), "stage_changed"))

	def test_long_bank_name_is_shortened_not_refused(self):
		real = frappe.db.get_value

		def bank_name(doctype, *args, **kwargs):
			if doctype == "A2C Participating Bank":
				return "B" * 60
			return real(doctype, *args, **kwargs)

		with mock.patch.object(frappe.db, "get_value", side_effect=bank_name):
			m = self.msg(notify.notify_application(app_doc(bank="BANK-1"), "application_submitted"))
		self.assertIn("B" * 29 + ".", m.message)

	def test_visit_scheduled_expires_at_the_visit(self):
		doc = visit_doc()
		notify.on_visit_insert(doc)
		name = frappe.db.get_value(
			"SMS Log", {"oan_reference_name": doc.name, "oan_event": "visit_scheduled"}
		)
		m = self.msg(name)
		self.assertEqual(
			(m.requested_numbers, m.oan_source_reference), (PHONE, f"a2c:{doc.name}:visit_scheduled")
		)
		self.assertIn("Kebele 01 office", m.message)
		self.assertIsNotNone(m.oan_expires_at)

	def test_visit_cancelled_only_on_the_change_to_cancelled(self):
		notify.on_visit_update(visit_doc(status="Cancelled"))  # status did not change
		notify.on_visit_update(visit_doc(status="Completed", changed=("status",)))
		self.assertFalse(
			frappe.db.exists(
				"SMS Log", {"oan_reference_name": "VSCH-2026-91001", "oan_event": "visit_cancelled"}
			)
		)
		notify.on_visit_update(visit_doc(status="Cancelled", changed=("status",)))
		self.assertTrue(
			frappe.db.exists(
				"SMS Log", {"oan_reference_name": "VSCH-2026-91001", "oan_event": "visit_cancelled"}
			)
		)

	def test_visit_time_as_stored_or_typed(self):
		"""A loaded Time field is a timedelta ("9:00:00"); the API may send "9:00"."""
		day = (datetime.now() + timedelta(days=2)).date().isoformat()
		for value in (timedelta(hours=9), "9:00", "09:00:00", None):
			self.assertIsNotNone(
				notify.notify_visit(visit_doc(visit_date=day, visit_time=value), "visit_scheduled"), value
			)

	def test_visit_hooks_never_raise(self):
		with mock.patch.object(notify, "notify_visit", side_effect=ValueError("bad time")):
			notify.on_visit_insert(visit_doc())
			notify.on_visit_update(visit_doc(status="Cancelled", changed=("status",)))

	def test_past_visit_sends_nothing(self):
		self.assertIsNone(notify.notify_visit(visit_doc(starts_in=-timedelta(days=1)), "visit_scheduled"))

	def test_visit_deadline_is_capped_inside_the_expiry_horizon(self):
		now = datetime.now(UTC)
		self.assertEqual(events.visit_deadline(now + timedelta(days=2), now), now + timedelta(days=2))
		self.assertEqual(
			events.visit_deadline(now + timedelta(days=30), now),
			now + events.MAX_EXPIRY_HORIZON - events.EXPIRY_SAFETY_MARGIN,
		)
		self.assertIsNone(events.visit_deadline(now - timedelta(hours=1), now))

	def test_every_seeded_text_fits_one_sms_at_maximum_field_lengths(self):
		longest = {"bank": 30, "app": 14, "stage": 30, "visit": 15, "date": 11, "time": 5, "place": 40}
		fields = {k: "W" * n for k, n in longest.items()}
		for code, title, *_ in NOTIFICATION_EVENTS:
			message = frappe.db.get_value("Notification", f"A2C: {title} (SMS)", "message")
			self.assertTrue(message, code)
			self.assertTrue(fits_one_sms(frappe.render_template(message, fields)), code)

	def test_hooks_wire_the_visit_events(self):
		hooks = frappe.get_hooks("doc_events").get("A2C Visit Schedule", {})
		self.assertIn("oan_a2c.oan_messaging.notify.on_visit_insert", hooks.get("after_insert", []))
		self.assertIn("oan_a2c.oan_messaging.notify.on_visit_update", hooks.get("on_update", []))
