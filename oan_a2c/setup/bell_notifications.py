"""Seed the in-app (bell) wording as core Notification records, like ``notifications.py`` does
for the SMS. ``oan_messaging/bell.py`` finds them by event code. Existing records are never
overwritten, so an admin's edits survive a migrate. No free text typed by users goes in a title.

A ``reason`` argument is appended on its own line when the caller gives one.
"""

import frappe

LOAN_APPLICATION = "A2C Loan Application"
LOAN_PRODUCT = "A2C Loan Product"
LEAD = "A2C Lead"

#: (event code, title, document type, English subject, English message or None, Jinja arguments
#: of the subject, of the message, whether a reason may follow)
BELL_EVENTS = (
	(
		"application_submitted_bank",
		"Application Submitted (Bank Team)",
		LOAN_APPLICATION,
		"New loan application submitted",
		"New loan application submitted for {0} ({1})",
		(),
		("label", "product"),
		False,
	),
	(
		"application_status_bank",
		"Application Status Changed (Bank Team and Agent)",
		LOAN_APPLICATION,
		"Loan application {0} is now {1}",
		"Loan Application {0} for {1} has been {2}",
		("app", "stage"),
		("app", "label", "stage"),
		True,
	),
	(
		"product_created",
		"Product Created (Bank Admins)",
		LOAN_PRODUCT,
		"New loan product created",
		"New loan product created: {0} ({1})",
		(),
		("product", "bank"),
		False,
	),
	(
		"product_status",
		"Product Status Changed (Bank Team)",
		LOAN_PRODUCT,
		"Loan product {0} is now {1}",
		"Loan product {0} ({1}) is now {2}",
		("product", "status"),
		("product", "bank", "status"),
		True,
	),
	(
		"lead_inbound_captured",
		"Inbound Lead Captured (Agent)",
		LEAD,
		"New inbound lead captured ({0})",
		None,
		("source",),
		(),
		False,
	),
	(
		"lead_inbound_event",
		"Inbound Lead Event (Agent)",
		LEAD,
		"New inbound event on lead ({0})",
		None,
		("source",),
		(),
		False,
	),
	(
		"lead_consent_received",
		"Consent Data Received (Agent)",
		LEAD,
		"Consent data received for lead",
		"Farmer profile details from OpenG2P have been saved for consent {0}.",
		(),
		("consent",),
		False,
	),
	(
		"lead_consent_failed",
		"Consent Data Failed (Agent)",
		LEAD,
		"Consent data processing failed",
		"Processing the OpenG2P consent webhook for {0} failed. See the Error Log.",
		(),
		("consent",),
		False,
	),
)


def _text(source, code, part, args):
	"""A Jinja expression that renders ``source`` translated, with ``args`` filled in."""
	context = f"A2C bell {code} {part}"
	return "{{ _(%r, context=%r)%s }}" % (source, context, f".format({', '.join(args)})" if args else "")


def seed_bell_notifications() -> None:
	"""Create the missing bell Notifications (idempotent, never overwrites)."""
	for code, title, document_type, subject, message, subject_args, message_args, reason in BELL_EVENTS:
		name = f"A2C: {title} (Bell)"
		if frappe.db.exists("Notification", name):
			continue
		body = _text(message, code, "message", message_args) if message else ""
		if reason:
			body += "{% if reason %}\n" + _text("Reason: {0}", code, "reason", ("reason",)) + "{% endif %}"
		frappe.get_doc(
			{
				"doctype": "Notification",
				"name": name,
				"subject": _text(subject, code, "subject", subject_args),
				"document_type": document_type,
				"event": "Method",
				"method": code,
				"channel": "System Notification",
				"message": body,
				"message_type": "Plain Text",
				"is_standard": 0,
				"enabled": 1,
				# Core requires a recipient row; bell.py names the users itself.
				"recipients": [{"receiver_by_document_field": "owner"}],
			}
		).insert(ignore_permissions=True)
