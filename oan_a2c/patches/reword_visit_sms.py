"""Give the visit SMS their new wording: the full address and no visit reference.

A Notification an admin has reworded is left alone.
"""

import frappe

from oan_a2c.setup.notifications import NOTIFICATION_EVENTS, notification_message

OLD_WORDING = {
	"visit_scheduled": (
		"OAN Credit: an agent will visit you on {0} at {1}, at {2}. Visit ref {3}.",
		("date", "time", "place", "visit"),
	),
	"visit_cancelled": (
		"OAN Credit: agent visit {0} on {1} is cancelled. Your agent will contact you to book a new time.",
		("visit", "date"),
	),
	"lead_assigned_visit": (
		"OAN Credit: lead {0} has been assigned to you, with a visit on {1} at {2}, at {3}.",
		("lead", "date", "time", "place"),
	),
}


def execute() -> None:
	for code, title, _document_type, source, args in NOTIFICATION_EVENTS:
		if code not in OLD_WORDING:
			continue
		name = f"A2C: {title} (SMS)"
		if frappe.db.get_value("Notification", name, "message") == notification_message(
			code, *OLD_WORDING[code]
		):
			frappe.db.set_value("Notification", name, "message", notification_message(code, source, args))
