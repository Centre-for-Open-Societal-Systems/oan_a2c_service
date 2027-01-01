"""The A2C Visit Schedule status vocabulary, derived from the active Workflow.

States, terminal states (states with no outgoing transition), and categories are read from
the `A2C Visit Schedule Workflow` record and its `Workflow State.style` values — no
hardcoded status names or substring checks. Also validates that the Workflow states stay
in sync with the DocType's `status` Select options.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

import frappe
from frappe import _

from oan_a2c.api.utils import get_workflow_definition

DOCTYPE = "A2C Visit Schedule"

# Trusted in-process guard for system-only visit cancellation.
# Cannot be set through Desk, RPC, form_dict, or document payloads.
_SYSTEM_VISIT_CANCEL: ContextVar[bool] = ContextVar("a2c_system_visit_cancel", default=False)

# Maps Workflow State style to the semantic category returned to clients.
_TERMINAL_STYLE_CATEGORIES = {
	"Success": "completed",
	"Warning": "missed",
	"Danger": "cancelled",
}


@contextmanager
def system_visit_cancel():
	"""Mark the current server execution context as trusted system visit cancellation."""
	token = _SYSTEM_VISIT_CANCEL.set(True)
	try:
		yield
	finally:
		_SYSTEM_VISIT_CANCEL.reset(token)


def is_system_visit_cancel() -> bool:
	"""True only inside `system_visit_cancel()`."""
	return _SYSTEM_VISIT_CANCEL.get()


def _workflow() -> dict:
	workflow = get_workflow_definition(DOCTYPE)
	if not workflow:
		frappe.throw(_("Active Workflow for {0} is not configured.").format(DOCTYPE))
	_validate_workflow_matches_meta(workflow)
	return workflow


def _validate_workflow_matches_meta(workflow: dict) -> None:
	"""Ensure active Workflow states match the DocType's `status` Select options."""
	field = frappe.get_meta(DOCTYPE).get_field("status")
	meta_options = (
		{opt.strip() for opt in (field.options or "").splitlines() if opt.strip()} if field else set()
	)
	workflow_states = {row["state"] for row in workflow.get("states", []) if row.get("state")}
	if meta_options and workflow_states != meta_options:
		frappe.throw(_("Workflow states for {0} do not match its status field options.").format(DOCTYPE))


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
		frappe.throw(_("Workflow states for {0} are not configured.").format(DOCTYPE))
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
