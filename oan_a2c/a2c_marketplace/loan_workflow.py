"""The A2C Loan Application Workflow: the loan's states, read from the installed workflow.

The workflow is the source of truth for a loan's status. Add or rename a state on the
A2C Loan Application Workflow (in Desk, or in DEFAULT_STATES and `install_loan_workflow`)
and the rest follows: the status fields link to Workflow State rather than list options,
bank stages are tied to any state after the draft, and the lead gets a matching
"Loan <state>" state (lead_workflow.py, reinstalled whenever this workflow is saved).

What a state means is read off the workflow, not its name:
  - the first state is the draft, the farmer's own pre-submission stage;
  - a state at docstatus 1 or 2 is terminal (the application is submitted or cancelled);
  - a terminal state whose Workflow State style is Success is a successful outcome
    (Disbursed), and one styled Danger a declined one (Rejected).
"""

import frappe

DOCTYPE = "A2C Loan Application"
WORKFLOW_NAME = "A2C Loan Application Workflow"

# The installed defaults: (state, docstatus, Workflow State style), in lifecycle order.
DEFAULT_STATES = (
	("Draft", "0", "Primary"),
	("Submitted", "0", "Info"),
	("In Review", "0", "Warning"),
	("Approved", "0", "Success"),
	("Rejected", "1", "Danger"),
	("Disbursed", "1", "Success"),
)
SUBMIT_ACTION = "Submit"
SUBMIT_ROLES = ("A2C Development Agent", "A2C Farmer")
BANK_ROLES = ("A2C Bank Agent", "A2C Bank Admin")

# The application's loan fields shown with each entry of a lead's bank status history.
LOAN_SNAPSHOT_FIELDS = (
	"requested_amount",
	"approved_amount",
	"interest_rate",
	"tenure_months",
	"loan_reason",
)


def _states() -> list[dict]:
	from oan_a2c.api.utils import get_workflow_definition

	workflow = get_workflow_definition(DOCTYPE)
	return [row for row in (workflow or {}).get("states", []) if row.get("state")]


def loan_states() -> tuple[str, ...]:
	"""Every state, in the workflow's order."""
	return tuple(row["state"] for row in _states())


def draft_state() -> str | None:
	"""The first state: the application before it is submitted to the bank."""
	states = loan_states()
	return states[0] if states else None


def pipeline_states() -> tuple[str, ...]:
	"""The states after the draft: the ones a bank stage and a lead can be at."""
	return loan_states()[1:]


def terminal_states() -> tuple[str, ...]:
	return tuple(row["state"] for row in _states() if str(row.get("doc_status") or "0") != "0")


def pending_states() -> tuple[str, ...]:
	"""Submitted and not yet decided: awaiting the bank."""
	terminal = terminal_states()
	return tuple(state for state in pipeline_states() if state not in terminal)


def _terminal_with_style(style: str) -> tuple[str, ...]:
	return tuple(
		state
		for state in terminal_states()
		if frappe.get_cached_value("Workflow State", state, "style") == style
	)


def successful_states() -> tuple[str, ...]:
	return _terminal_with_style("Success")


def rejected_states() -> tuple[str, ...]:
	return _terminal_with_style("Danger")


def entry_state() -> str | None:
	"""The state submitting a draft leads to."""
	from oan_a2c.api.utils import get_workflow_definition

	draft = draft_state()
	for row in (get_workflow_definition(DOCTYPE) or {}).get("transitions", []):
		if row.get("state") == draft and row.get("next_state") != draft:
			return row["next_state"]
	pipeline = pipeline_states()
	return pipeline[0] if pipeline else None


def install_loan_workflow() -> None:
	"""Create the A2C Loan Application Workflow, or seed any missing states and transitions.

	Existing states and transitions (including allowed roles an admin set in Desk)
	are kept intact; default seed roles are added only when a transition is missing.
	Draft is submitted by a Development Agent or the farmer. From then on the bank moves the
	application forward to any later state, or to a terminal one. The lead workflow
	follows (Workflow on_update -> lead_workflow.on_workflow_update).
	"""
	for state, _docstatus, style in DEFAULT_STATES:
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc(
				{"doctype": "Workflow State", "workflow_state_name": state, "style": style}
			).insert(ignore_permissions=True)

	draft = DEFAULT_STATES[0][0]
	transitions = [
		{"state": draft, "action": SUBMIT_ACTION, "next_state": DEFAULT_STATES[1][0], "allowed": role}
		for role in SUBMIT_ROLES
	]
	pipeline = DEFAULT_STATES[1:]
	for state, docstatus, _style in pipeline:
		if docstatus != "0":
			continue
		for next_state, _next_docstatus, _next_style in pipeline:
			if next_state == state:
				continue
			transitions.extend(
				{"state": state, "action": move_action(next_state), "next_state": next_state, "allowed": role}
				for role in BANK_ROLES
			)

	for action in {row["action"] for row in transitions}:
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert(
				ignore_permissions=True
			)

	def _default_editor(index: int, docstatus: str) -> str:
		if docstatus != "0":
			return "System Manager"
		return "A2C Development Agent" if index == 0 else BANK_ROLES[0]

	if frappe.db.exists("Workflow", WORKFLOW_NAME):
		workflow = frappe.get_doc("Workflow", WORKFLOW_NAME)
		existing_states = {row.state for row in workflow.states}
		existing_transitions = {(row.state, row.action, row.next_state) for row in workflow.transitions}
		changed = False
		# Keep existing states (and admin-edited allow_edit) untouched; add only missing ones.
		for i, (state, docstatus, _style) in enumerate(DEFAULT_STATES):
			if state not in existing_states:
				workflow.append(
					"states",
					{"state": state, "doc_status": docstatus, "allow_edit": _default_editor(i, docstatus)},
				)
				existing_states.add(state)
				changed = True
		# Seed default transition rows only when no row exists for (state, action, next_state).
		grouped: dict[tuple[str, str, str], list[dict]] = {}
		for row in transitions:
			key = (row["state"], row["action"], row["next_state"])
			grouped.setdefault(key, []).append(row)
		for key, rows in grouped.items():
			if key in existing_transitions:
				continue
			for row in rows:
				workflow.append("transitions", {**row, "allow_self_approval": 1})
			existing_transitions.add(key)
			changed = True
		if changed:
			workflow.save(ignore_permissions=True)
		return

	workflow = frappe.new_doc("Workflow")
	workflow.workflow_name = WORKFLOW_NAME
	workflow.document_type = DOCTYPE
	workflow.is_active = 1
	workflow.workflow_state_field = "workflow_state"
	workflow.send_email_alert = 0
	for i, (state, docstatus, _style) in enumerate(DEFAULT_STATES):
		workflow.append(
			"states", {"state": state, "doc_status": docstatus, "allow_edit": _default_editor(i, docstatus)}
		)
	for row in transitions:
		workflow.append("transitions", {**row, "allow_self_approval": 1})
	workflow.insert(ignore_permissions=True)


def move_action(state: str) -> str:
	"""The workflow action that moves a record to `state`."""
	return f"Move to {state}"
