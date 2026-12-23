"""Credit (A2C) farmer SMS: raise events through ``oan_messaging_service.queue_sms``.

Application events are raised from the API functions that change the application
(``submit_application``, ``update_loan_status``), not from ``on_update``: A2C mirrors
``status`` with ``db_set``, which skips ``on_update``. Visit events use the
A2C Visit Schedule ``doc_events`` in ``hooks.py``, because inserting a schedule or
cancelling it is itself the business event.

``queue_sms`` only inserts an outbox row in the current transaction; the connector sends
it after commit. It never raises, so an SMS problem never blocks a loan action.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.translate import print_language
from frappe.utils import get_system_timezone, get_time, getdate, today
from oan_messaging_service.api import queue_sms

from .events import event_for_transition, visit_deadline

DEFAULT_VISIT_TIME = "09:00:00"


def _queue(
	event: str,
	doc: Any,
	phone: str | None,
	lang: str,
	fields: dict[str, str],
	expires_at: datetime | None = None,
) -> str | None:
	queued = None
	# One Notification per event: its message is the wording and ``enabled`` the switch.
	for name in frappe.get_all(
		"Notification",
		filters={
			"document_type": doc.doctype,
			"event": "Method",
			"method": event,
			"channel": "SMS",
			"enabled": 1,
		},
		pluck="name",
	):
		notification = frappe.get_doc("Notification", name)
		context = {"doc": doc, **fields}
		if notification.condition and not frappe.safe_eval(notification.condition, None, context):
			continue
		with print_language(lang):
			# nosemgrep: frappe-semgrep-rules.rules.security.frappe-ssti
			text = frappe.render_template(notification.message, context).strip()
		queued = queue_sms(
			recipient=phone,
			text=text,
			purpose="transactional",
			source_reference=f"a2c:{doc.name}:{event}",
			reference_doctype=doc.doctype,
			reference_name=doc.name,
			event=event,
			language=lang,
			expires_at=expires_at,
		)
	return queued


def notify_application(doc: Any, event: str | None) -> str | None:
	"""Queue ``event`` about a loan application; returns the OAN Message name or None."""
	if not event:
		return None
	bank = doc.get("bank")
	bank_name = (
		(frappe.db.get_value("A2C Participating Bank", bank, "bank_name") if bank else "") or ""
	).strip() or "your bank"
	if len(bank_name) > 30:
		bank_name = bank_name[:29].rstrip() + "."
	raw_lang = (doc.get("language") or "").strip()
	if raw_lang and frappe.db.exists("Language", raw_lang):
		lang = raw_lang
	else:
		lang = (raw_lang and frappe.db.get_value("Language", {"language_name": raw_lang}, "name")) or "en"
	fields = {
		"bank": bank_name,
		"app": doc.name,
		"stage": (doc.get("stage_label") or "")[:30],
	}
	return _queue(event, doc, doc.get("phone_number"), lang, fields)


def notify_status_change(
	doc: Any, new_status: str, stage_label: str | None, status_changed: bool = True
) -> str | None:
	"""Queue the farmer event for a status or stage change, if it has one.

	A stage move on an application that is already decided (a terminal workflow state) is
	not news to the farmer, except a bank recording the payout afterwards.
	"""
	from oan_a2c.a2c_marketplace.loan_workflow import terminal_states

	event = event_for_transition(new_status, stage_label)
	if new_status in terminal_states() and not status_changed and event != "loan_disbursed":
		return None
	return notify_application(doc, event)


def _visit_when(schedule: Any) -> tuple[dict[str, str], datetime] | None:
	"""The date, time and place of a visit as message fields, and when the message expires
	(the visit's start). None without a date, or for a visit that has started."""
	if not schedule.get("visit_date"):
		return None
	# Time fields arrive as timedelta (loaded) or as strings such as "9:00" (from the API).
	tz = ZoneInfo(get_system_timezone())
	start = (
		datetime.combine(
			getdate(schedule.visit_date), get_time(schedule.get("visit_time") or DEFAULT_VISIT_TIME)
		)
		.replace(tzinfo=tz)
		.astimezone(UTC)
	)
	deadline = visit_deadline(start, datetime.now(UTC))
	if deadline is None:
		return None
	local = start.astimezone(tz)
	area = schedule.get("administrative_area")
	area_name = frappe.db.get_value("A2C Administrative Area", area, "area_name") if area else None
	place = (schedule.get("meeting_location") or area_name or "the agreed place").strip()
	fields = {
		"visit": schedule.name,
		"date": f"{local.day} {local:%b %Y}",
		"time": f"{local:%H:%M}",
		"place": place[:40],
	}
	return fields, deadline


def notify_visit(schedule: Any, event: str) -> str | None:
	"""Queue a visit event; it expires when the visit starts. None for a past visit."""
	when = _visit_when(schedule)
	if when is None:
		return None
	fields, deadline = when
	lead = schedule.get("lead")
	phone = frappe.db.get_value("A2C Lead", lead, "phone_number") if lead else None
	return _queue(event, schedule, phone, "en", fields, expires_at=deadline)


def _upcoming_visit(lead: str) -> Any | None:
	"""The lead's next visit that is still to come, if any."""
	names = frappe.get_all(
		"A2C Visit Schedule",
		filters={"lead": lead, "status": "Scheduled", "visit_date": [">=", today()]},
		order_by="visit_date asc, visit_time asc",
		pluck="name",
		limit=10,
	)
	for name in names:
		visit = frappe.get_doc("A2C Visit Schedule", name)
		if _visit_when(visit):
			return visit
	return None


def notify_assignee(lead: Any, visit: Any | None = None) -> str | None:
	"""Tell the agent a lead is assigned to, and when its visit is if one is scheduled.

	A lead with no agent sends nothing, so a visit on an unassigned lead is silent. ``visit``
	is the one just scheduled; without it the lead's next upcoming visit is looked up.
	"""
	assignee = lead.get("assigned_to")
	phone = frappe.db.get_value("User", assignee, "mobile_no") if assignee else None
	if not phone:
		return None
	visit = visit or _upcoming_visit(lead.name)
	when = _visit_when(visit) if visit else None
	if when is None:
		return _queue("lead_assigned", lead, phone, "en", {"lead": lead.name})
	fields, deadline = when
	return _queue(
		"lead_assigned_visit", lead, phone, "en", {**fields, "lead": lead.name}, expires_at=deadline
	)


def _never_block(event: str, doc: Any) -> None:
	"""A visit hook must never fail the visit action because of an SMS."""
	try:
		notify_visit(doc, event)
	except Exception as exc:
		frappe.log_error(f"A2C SMS not queued for {doc.name}/{event}: {type(exc).__name__}", "OAN Messaging")


def _never_block_assignee(lead: Any, visit: Any | None = None) -> None:
	try:
		notify_assignee(lead, visit)
	except Exception as exc:
		frappe.log_error(
			f"A2C SMS not queued for {lead.name}/assignee: {type(exc).__name__}", "OAN Messaging"
		)


def _never_block_visit_assignee(visit: Any) -> None:
	"""Tell the lead's agent about a new visit; a lead nobody holds sends nothing."""
	try:
		lead = visit.get("lead")
		if lead and frappe.db.get_value("A2C Lead", lead, "assigned_to"):
			notify_assignee(frappe.get_doc("A2C Lead", lead), visit)
	except Exception as exc:
		frappe.log_error(
			f"A2C SMS not queued for {visit.name}/assignee: {type(exc).__name__}", "OAN Messaging"
		)


def on_visit_insert(doc: Any, method: str | None = None) -> None:
	if (doc.get("status") or "Scheduled") == "Scheduled":
		_never_block("visit_scheduled", doc)
		_never_block_visit_assignee(doc)


def on_visit_update(doc: Any, method: str | None = None) -> None:
	if doc.has_value_changed("status") and doc.get("status") == "Cancelled":
		_never_block("visit_cancelled", doc)


def on_lead_insert(doc: Any, method: str | None = None) -> None:
	if doc.get("assigned_to"):
		_never_block_assignee(doc)


def on_lead_update(doc: Any, method: str | None = None) -> None:
	if doc.get("assigned_to") and doc.has_value_changed("assigned_to"):
		_never_block_assignee(doc)
