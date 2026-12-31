"""The A2C Visit Schedule status vocabulary, derived from the active Workflow.

States, terminal states (states with no outgoing transition), and categories are read from
the `A2C Visit Schedule Workflow` record and its `Workflow State.style` values — no
hardcoded status names or substring checks.
"""

from __future__ import annotations

import frappe

from oan_a2c.api.utils import get_workflow_definition

DOCTYPE = "A2C Visit Schedule"

# Maps Workflow State style to the semantic category returned to clients.
_TERMINAL_STYLE_CATEGORIES = {
	"Success": "completed",
	"Warning": "missed",
	"Danger": "cancelled",
}


def _workflow() -> dict:
	workflow = get_workflow_definition(DOCTYPE)
	if not workflow:
		frappe.throw(f"Active Workflow for {DOCTYPE} is not configured.")
	return workflow


def _states() -> list[dict]:
	return [row for row in _workflow().get("states", []) if row.get("state")]


def _transitions() -> list[dict]:
	return [row for row in _workflow().get("transitions", []) if row.get("state") and row.get("next_state")]


def visit_statuses() -> tuple[str, ...]:
	"""Every state in the active workflow, in definition order."""
	return tuple(row["state"] for row in _states())


def initial_visit_status() -> str:
	"""The first state in the active workflow."""
	states = visit_statuses()
	if not states:
		frappe.throw(f"Workflow states for {DOCTYPE} are not configured.")
	return states[0]


def terminal_visit_statuses() -> tuple[str, ...]:
	"""States with no outgoing transitions in the active workflow."""
	sources = {row["state"] for row in _transitions()}
	return tuple(state for state in visit_statuses() if state not in sources)


def is_terminal_visit_status(status: str | None) -> bool:
	"""True when `status` has no outgoing workflow transitions."""
	return bool(status) and status in terminal_visit_statuses()


def _state_style(status: str | None) -> str:
	if not status:
		return ""
	return (frappe.get_cached_value("Workflow State", status, "style") or "").strip()


def status_category(status: str | None) -> str:
	"""Semantic category derived from the workflow structure and Workflow State style."""
	if not status or status not in visit_statuses():
		return "unknown"
	if not is_terminal_visit_status(status):
		return "scheduled"
	return _TERMINAL_STYLE_CATEGORIES.get(_state_style(status), "unknown")


def cancelled_visit_status() -> str:
	"""The system-only cancellation state (terminal state with style Danger)."""
	for state in terminal_visit_statuses():
		if _state_style(state) == "Danger":
			return state
	raise ValueError(f"No terminal Danger (cancelled) state configured in {DOCTYPE} Workflow.")


def system_cancel_action() -> str:
	"""The workflow action that moves the initial state to the cancellation state."""
	initial = initial_visit_status()
	cancelled = cancelled_visit_status()
	for row in _transitions():
		if row["state"] == initial and row["next_state"] == cancelled:
			return row["action"]
	raise ValueError(f"No workflow transition from {initial} to {cancelled} configured on {DOCTYPE}.")


def outcome_visit_statuses() -> tuple[str, ...]:
	"""Terminal states reachable via user outcome actions (excludes cancellation)."""
	cancelled = cancelled_visit_status()
	return tuple(state for state in terminal_visit_statuses() if state != cancelled)


def allowed_next_statuses(current_status: str | None) -> tuple[str, ...]:
	"""User-selectable target states reachable from `current_status`."""
	if not current_status or is_terminal_visit_status(current_status):
		return ()
	cancelled = cancelled_visit_status()
	return tuple(
		dict.fromkeys(
			row["next_state"]
			for row in _transitions()
			if row["state"] == current_status and row["next_state"] != cancelled
		)
	)
