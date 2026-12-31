"""The A2C Visit Schedule status vocabulary.

Derived from the `status` Select field options on the A2C Visit Schedule DocType
so there is one source of truth for the status list and transition rules.
"""

from __future__ import annotations

import frappe

DOCTYPE = "A2C Visit Schedule"


def visit_statuses() -> tuple[str, ...]:
	"""All valid visit schedule statuses from the DocType metadata, in option order."""
	field = frappe.get_meta(DOCTYPE).get_field("status")
	if not field or not field.options:
		return ()
	return tuple(opt.strip() for opt in field.options.splitlines() if opt.strip())


def initial_visit_status() -> str:
	"""The default status assigned to a newly created visit schedule."""
	field = frappe.get_meta(DOCTYPE).get_field("status")
	if field and field.default:
		return field.default.strip()
	statuses = visit_statuses()
	if not statuses:
		frappe.throw("A2C Visit Schedule status options are not configured.")
	return statuses[0]


def terminal_visit_statuses() -> tuple[str, ...]:
	"""Statuses with no outgoing transitions (every status after the initial status)."""
	initial = initial_visit_status()
	return tuple(s for s in visit_statuses() if s != initial)


def cancelled_visit_status() -> str:
	"""The system-only cancellation status from the DocType metadata."""
	for status in visit_statuses():
		if "cancel" in status.lower():
			return status
	raise ValueError(f"No cancellation status configured on {DOCTYPE}.")


def outcome_visit_statuses() -> tuple[str, ...]:
	"""Statuses that only the lead's assigned visiting agent may record."""
	cancelled = cancelled_visit_status()
	return tuple(s for s in terminal_visit_statuses() if s != cancelled)


def completed_visit_status() -> str:
	"""The outcome status indicating the visit took place."""
	for status in outcome_visit_statuses():
		if "complet" in status.lower():
			return status
	raise ValueError(f"No completed status configured on {DOCTYPE}.")


def missed_visit_status() -> str:
	"""The outcome status indicating the visit did not take place."""
	for status in outcome_visit_statuses():
		if "miss" in status.lower():
			return status
	raise ValueError(f"No missed status configured on {DOCTYPE}.")


def is_terminal_visit_status(status: str | None) -> bool:
	"""True when `status` is a terminal visit status with no outgoing transitions."""
	return bool(status) and status in terminal_visit_statuses()


def allowed_next_statuses(current_status: str | None) -> tuple[str, ...]:
	"""User-selectable statuses reachable from `current_status` (system-only cancel excluded)."""
	if not current_status or is_terminal_visit_status(current_status):
		return ()
	return outcome_visit_statuses()
