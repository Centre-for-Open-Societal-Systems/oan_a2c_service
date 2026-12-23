"""In-app (bell) notifications: the wording is a core Notification record per event.

Same arrangement as the SMS in ``notify.py``: one Notification on core's "Method" trigger per
event, with the "System Notification" channel; its subject and message are the wording and
``enabled`` the switch. The records are seeded by ``setup/bell_notifications.py``.
``oan_auth_service`` creates the Notification Log rows.
"""

from __future__ import annotations

from typing import Any

import frappe
from oan_auth_service.api.v1.notifications import notify_users

CHANNEL = "System Notification"


def notify_bell(
	event: str,
	users: list[str],
	doc: Any,
	fields: dict[str, Any] | None = None,
	notification_type: str = "Alert",
) -> None:
	"""Ring the bell of ``users`` for ``event`` about ``doc``. Best-effort, never raises."""
	try:
		context = {"doc": doc, **(fields or {})}
		for name in frappe.get_all(
			"Notification",
			filters={
				"document_type": doc.doctype,
				"event": "Method",
				"method": event,
				"channel": CHANNEL,
				"enabled": 1,
			},
			pluck="name",
		):
			notification = frappe.get_doc("Notification", name)
			if notification.condition and not frappe.safe_eval(notification.condition, None, context):
				continue
			# nosemgrep: frappe-semgrep-rules.rules.security.frappe-ssti
			subject = frappe.render_template(notification.subject, context).strip()
			# nosemgrep: frappe-semgrep-rules.rules.security.frappe-ssti
			message = frappe.render_template(notification.message or "", context).strip()
			notify_users(users, subject, message or subject, doc.doctype, doc.name, notification_type)
	except Exception:
		frappe.log_error(f"A2C bell not sent for {doc.name}/{event}", "OAN Messaging")
