"""The A2C Lead Workflow: the lead's states and the moves between them, as data.

People take two kinds of action on a lead: assigning it (once verified, to a bank's agent or to a
Development Agent), which only the helpdesks and platform admins may, and rejecting it, which whoever
holds `reject` on A2C Lead may (the API checks it and makes the move as the system). Every other
move is the system's, made as it follows consent (Verify) and the loan application
(the "Loan <state>" statuses); those are allowed to System Manager and made through
set_lead_status, which acts as Administrator.

The loan statuses are one per A2C Loan Application Workflow state after the draft, so the
workflow is rebuilt whenever the loan workflow is saved (`on_workflow_update`, a
doc_events hook) and a state added to the loan shows up on the lead. Change the funnel
moves here, then run `install_lead_workflow` (the migration does).
"""

import frappe
from frappe import _

from oan_a2c.a2c_marketplace.lead_status import (
	ACTIVE,
	ASSIGNED_BANK_AGENT,
	ASSIGNED_DEVELOPMENT_AGENT,
	ASSIGNED_STATUSES,
	DUPLICATE,
	REJECTED,
	VERIFIED,
	VERIFIED_STATUSES,
	lead_status_for_loan,
	lead_statuses,
	loan_statuses,
	terminal_lead_statuses,
)
from oan_a2c.a2c_marketplace.loan_workflow import DOCTYPE as LOAN_DOCTYPE
from oan_a2c.a2c_marketplace.loan_workflow import move_action, pipeline_states, terminal_states
from oan_a2c.api.utils import apply_status_transition
from oan_a2c.oan_messaging.bell import notify_bell

WORKFLOW_NAME = "A2C Lead Workflow"
# Default seed roles for install_lead_workflow() only. Never use these in runtime access checks;
# runtime checks read the Workflow transitions stored in the database and Frappe DocPerms.
_DEFAULT_SYSTEM_ROLE = "System Manager"
_DEFAULT_HELPDESK_ROLES = ("A2C Bank Helpdesk", "A2C ATI Helpdesk", "A2C Administrator", _DEFAULT_SYSTEM_ROLE)

FUNNEL_STYLES = {
	ACTIVE: "Primary",
	ASSIGNED_BANK_AGENT: "Info",
	ASSIGNED_DEVELOPMENT_AGENT: "Info",
	VERIFIED: "Info",
	REJECTED: "Danger",
	DUPLICATE: "Warning",
}

# (from states, action, to state, default seed roles when a transition is missing)
_FUNNEL_MOVES = (
	(
		(VERIFIED, ASSIGNED_DEVELOPMENT_AGENT),
		"Assign to Bank Agent",
		ASSIGNED_BANK_AGENT,
		_DEFAULT_HELPDESK_ROLES,
	),
	(
		(VERIFIED, ASSIGNED_BANK_AGENT),
		"Assign to Development Agent",
		ASSIGNED_DEVELOPMENT_AGENT,
		_DEFAULT_HELPDESK_ROLES,
	),
	(ASSIGNED_STATUSES, "Unassign", VERIFIED, _DEFAULT_HELPDESK_ROLES),
	((ACTIVE, *VERIFIED_STATUSES), "Reject", REJECTED, _DEFAULT_HELPDESK_ROLES),
	((ACTIVE,), "Verify", VERIFIED, (_DEFAULT_SYSTEM_ROLE,)),
	((ACTIVE,), "Mark as Duplicate", DUPLICATE, (_DEFAULT_SYSTEM_ROLE,)),
	(VERIFIED_STATUSES, "Mark as Duplicate", DUPLICATE, _DEFAULT_HELPDESK_ROLES),
)


def _moves() -> list[tuple]:
	"""The funnel moves, then one per loan status: from a verified lead, or from a loan
	status the loan can still move on from, to every other loan status."""
	terminal = {lead_status_for_loan(state) for state in terminal_states()}
	loan = [lead_status_for_loan(state) for state in pipeline_states()]
	moves = list(_FUNNEL_MOVES)
	non_terminal_loan = tuple(s for s in loan if s not in terminal)
	if non_terminal_loan:
		moves.append((non_terminal_loan, "Release to Verified", VERIFIED, (_DEFAULT_SYSTEM_ROLE,)))
	for to_state in loan:
		sources = (*VERIFIED_STATUSES, *(s for s in loan if s != to_state and s not in terminal))
		moves.append((sources, move_action(to_state), to_state, (_DEFAULT_SYSTEM_ROLE,)))
	return moves


def install_lead_workflow() -> None:
	"""Create the A2C Lead Workflow, or seed any missing states and transitions.

	Existing states and transitions (including allowed roles an admin set in Desk)
	are kept intact; default seed roles are added only when a transition is missing.
	"""
	loan_styles = {
		lead_status_for_loan(state): frappe.db.get_value("Workflow State", state, "style") or "Primary"
		for state in pipeline_states()
	}
	for state in lead_statuses():
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc(
				{
					"doctype": "Workflow State",
					"workflow_state_name": state,
					"style": FUNNEL_STYLES.get(state) or loan_styles[state],
				}
			).insert(ignore_permissions=True)

	moves = _moves()
	for action in dict.fromkeys(action for _states, action, _to, _roles in moves):
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert(
				ignore_permissions=True
			)

	if frappe.db.exists("Workflow", WORKFLOW_NAME):
		workflow = frappe.get_doc("Workflow", WORKFLOW_NAME)
		existing_states = {row.state for row in workflow.states}
		existing_transitions = {(row.state, row.action, row.next_state) for row in workflow.transitions}
		changed = False
		# Keep existing states (and admin-edited allow_edit) untouched; add only missing ones.
		for state in lead_statuses():
			if state not in existing_states:
				workflow.append(
					"states", {"state": state, "doc_status": "0", "allow_edit": "A2C Administrator"}
				)
				existing_states.add(state)
				changed = True
		# Seed default transition rows only when no row exists for (state, action, next_state).
		for states, action, to_state, roles in moves:
			for state in states:
				key = (state, action, to_state)
				if key in existing_transitions:
					continue
				for role in roles:
					workflow.append(
						"transitions",
						{"state": state, "action": action, "next_state": to_state, "allowed": role},
					)
				existing_transitions.add(key)
				changed = True
		if changed:
			workflow.save(ignore_permissions=True)
		return

	workflow = frappe.new_doc("Workflow")
	workflow.workflow_name = WORKFLOW_NAME
	workflow.document_type = "A2C Lead"
	workflow.is_active = 1
	workflow.workflow_state_field = "workflow_state"
	workflow.send_email_alert = 0
	# Nobody edits a lead by hand, only the platform.
	for state in lead_statuses():
		workflow.append("states", {"state": state, "doc_status": "0", "allow_edit": "A2C Administrator"})
	for states, action, to_state, roles in moves:
		for state in states:
			for role in roles:
				workflow.append(
					"transitions", {"state": state, "action": action, "next_state": to_state, "allowed": role}
				)
	workflow.insert(ignore_permissions=True)


def on_workflow_update(doc, method=None) -> None:
	"""Rebuild the lead workflow when the loan workflow changes, so the lead keeps one
	"Loan <state>" status per loan state."""
	if doc.document_type != LOAN_DOCTYPE or not doc.is_active:
		return
	# The loan workflow's definition is cached by its modified time, which this save moved.
	install_lead_workflow()


def log_lead_status_change(lead_id, status, reason=None):
	"""Add the "Changed to <status>" event to a lead's timeline."""
	from oan_a2c.api.auth import user_display_email

	description = _("Changed to {0}").format(status)
	if reason:
		description += f"\nReason: {reason}"
	actor_label = user_display_email(frappe.session.user)
	if actor_label:
		description += f"\nUpdated by: {actor_label}"

	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead_id
	audit_event.event_type = "Status Changed"
	audit_event.event_title = "Status Updated"
	audit_event.event_description = description
	audit_event.insert(ignore_permissions=True)


def set_lead_status(lead_id, status, reason=None):
	"""Move a lead to `status` as the system, through the A2C Lead Workflow, and log it.

	The system's moves (Verify and the loan statuses) are allowed to System Manager, which
	the person behind the request rarely holds, so the move runs as Administrator. A move
	the workflow has no transition for raises. No-op if the lead is already there.
	"""
	lead = frappe.get_doc("A2C Lead", lead_id)
	if (lead.get("workflow_state") or lead.status) == status:
		return False

	actor = frappe.session.user
	form_dict = frappe.local.form_dict
	frappe.set_user("Administrator")  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
	try:
		apply_status_transition(lead, status)
	finally:
		frappe.set_user(actor)  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
		frappe.local.form_dict = form_dict

	log_lead_status_change(lead_id, status, reason)
	return True


def cancel_scheduled_visits_for_lead(lead_id: str) -> list[str]:
	"""System-only cancel for all open visits when a lead enters a terminal lead status.

	Idempotent: selects only visits still in the workflow's initial state, so repeat calls
	send no second SMS and no second DA Services cancellation. Uses the trusted in-process
	`system_visit_cancel()` context (no Cancel transition is exposed in the Workflow).
	DA Services cancellations are queued after commit, so local and remote state cannot
	diverge because the lead transaction later rolls back.
	"""
	from oan_a2c.a2c_marketplace.visit_status import (
		cancelled_visit_status,
		initial_visit_status,
		system_visit_cancel,
	)
	from oan_a2c.api.v1 import da_services_client

	if not lead_id:
		return []

	open_visits = frappe.get_all(
		"A2C Visit Schedule",
		filters={"lead": lead_id, "status": initial_visit_status()},
		pluck="name",
	)
	if not open_visits:
		return []

	cancelled_status = cancelled_visit_status()
	cancelled = []
	actor = frappe.session.user
	form_dict = frappe.local.form_dict
	frappe.set_user("Administrator")  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
	try:
		for visit_name in open_visits:
			da_visit_id = None
			sp = f"cancel_visit_{visit_name}".replace("-", "_")[:60]
			frappe.db.savepoint(sp)
			try:
				visit = frappe.get_doc("A2C Visit Schedule", visit_name)
				da_visit_id = visit.da_visit_id
				with system_visit_cancel():
					visit.status = cancelled_status
					visit.flags.ignore_mandatory = True
					visit.save(ignore_permissions=True)
				cancelled.append(visit_name)
			except Exception:
				frappe.db.rollback(save_point=sp)
				frappe.log_error(
					title=f"System visit cancel failed | {visit_name}",
					message=f"Could not cancel visit {visit_name} for terminal lead {lead_id}.\n"
					+ frappe.get_traceback(),
				)
				continue

			if da_visit_id and da_services_client.enabled():
				frappe.enqueue(
					"oan_a2c.a2c_marketplace.lead_workflow.cancel_da_visit",
					queue="short",
					job_id=f"a2c_cancel_visit_{visit_name}",
					enqueue_after_commit=True,
					visit_name=visit_name,
					da_visit_id=da_visit_id,
				)
	finally:
		frappe.set_user(actor)  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
		frappe.local.form_dict = form_dict
	return cancelled


def cancel_da_visit(visit_name: str, da_visit_id: str) -> None:
	"""Cancel the remote DA visit, retrying failures through Frappe's background-job runner."""
	from oan_a2c.api.v1 import da_services_client

	try:
		da_services_client.cancel(da_visit_id)
	except Exception as exc:
		frappe.logger().error(
			f"DA visit cancel failed for {visit_name} ({da_visit_id}): {type(exc).__name__}"
		)
		raise frappe.RetryBackgroundJobError(
			f"DA visit cancel failed for {visit_name} ({da_visit_id})"
		) from exc


def backfill_terminal_lead_visits() -> int:
	"""Cancel open visits on leads already terminal when this migration runs."""
	terminal_statuses = terminal_lead_statuses()
	if not terminal_statuses:
		return 0

	lead_ids = frappe.get_all(
		"A2C Lead",
		filters={"status": ["in", terminal_statuses]},
		pluck="name",
	)
	return sum(len(cancel_scheduled_visits_for_lead(lead_id)) for lead_id in lead_ids)


def _farmer_profiles_for_lead(farmer_profile: str | None, consent_id: str | None) -> list[str]:
	"""Return all A2C Farmer Profile names linked to this lead's farmer, sorted."""
	from oan_a2c.a2c_marketplace.farmer_identity import find_profiles_by_fayda_id

	profiles: list[str] = []
	fayda_ids: list[str] = []

	if farmer_profile:
		profiles.append(farmer_profile)
		profile_row = frappe.db.get_value(
			"A2C Farmer Profile", farmer_profile, ["fayda_id", "farmer_id"], as_dict=True
		)
		if profile_row:
			fayda_ids.extend(v for v in (profile_row.fayda_id, profile_row.farmer_id) if v)

	if consent_id:
		consent_fayda = frappe.db.get_value("A2C Consent Request", consent_id, "farmer_fayda_id")
		if consent_fayda:
			fayda_ids.append(consent_fayda)

	for fid in fayda_ids:
		for name in find_profiles_by_fayda_id(fid):
			if name not in profiles:
				profiles.append(name)

	return sorted(profiles)


def _reject_transitions_have_condition() -> bool:
	"""True when any Reject transition on the lead workflow defines a condition expression."""
	return bool(
		frappe.db.exists(
			"Workflow Transition",
			{"parent": WORKFLOW_NAME, "action": "Reject", "condition": ("is", "set")},
		)
	)


def can_reject_lead(
	lead_doc,
	*,
	cache: dict[tuple[str | None, str | None], bool] | None = None,
	has_conditions: bool | None = None,
) -> bool:
	"""True when the caller can reject ``lead_doc`` under both DocPerm and workflow rules.

	``lead_doc`` must be a real ``Document`` (Frappe 16's ``has_user_permission`` reads
	``doc.meta``). Checks document-level ``reject`` permission (which enforces User
	Permissions such as ``assigned_to``) and ``frappe.model.workflow.get_transitions``
	(state, roles, and transition conditions). When ``cache`` is supplied and no Reject
	transition defines a condition, workflow transition results are cached per
	``(workflow_state, status)``.
	"""
	from frappe.model.document import Document
	from frappe.model.workflow import get_transitions

	if not isinstance(lead_doc, Document):
		raise TypeError("can_reject_lead requires a Frappe Document")

	if not frappe.has_permission("A2C Lead", "reject", doc=lead_doc):
		return False

	use_cache = cache is not None and not has_conditions
	cache_key = (lead_doc.get("workflow_state"), lead_doc.get("status"))
	if use_cache and cache_key in cache:
		return cache[cache_key]

	allowed = any(t.get("action") == "Reject" for t in get_transitions(lead_doc))
	if use_cache:
		cache[cache_key] = allowed
	return allowed


def can_mark_duplicate_lead(lead_doc) -> bool:
	"""True when the caller can mark an unassigned ``lead_doc`` as Duplicate.

	Enforces the same gate as the possible-duplicate warning: unassigned, document-level
	``reject`` permission (User Permissions such as ``assigned_to``), and the workflow's
	``Mark as Duplicate`` transition (state, roles, and transition conditions).
	"""
	from frappe.model.document import Document
	from frappe.model.workflow import get_transitions

	if not isinstance(lead_doc, Document):
		raise TypeError("can_mark_duplicate_lead requires a Frappe Document")

	if lead_doc.get("assigned_to"):
		return False

	if not frappe.has_permission("A2C Lead", "reject", doc=lead_doc):
		return False

	return any(t.get("action") == "Mark as Duplicate" for t in get_transitions(lead_doc))


def visible_lead_ids(lead_ids: list[str]) -> set[str]:
	"""Return the subset of ``lead_ids`` the caller may read via ``frappe.get_list``."""
	unique_ids = list(dict.fromkeys(lid for lid in lead_ids if lid))
	if not unique_ids:
		return set()
	return set(
		frappe.get_list(
			"A2C Lead",
			filters={"name": ("in", unique_ids)},
			pluck="name",
			limit_page_length=0,
		)
	)


def _find_open_leads_for_farmer(
	lead_id: str, profiles: list[str], *, respect_permissions: bool = False
) -> list[str]:
	"""Return other non-terminal leads for the same farmer profiles, ordered oldest first."""
	if not profiles:
		return []

	query = frappe.get_list if respect_permissions else frappe.get_all
	return query(
		"A2C Lead",
		filters={
			"farmer_profile": ("in", profiles),
			"name": ("!=", lead_id),
			"status": ("not in", terminal_lead_statuses()),
		},
		order_by="creation asc, name asc",
		pluck="name",
	)


def _split_open_leads_by_loan(other_leads: list[str]) -> tuple[list[str], list[str]]:
	"""Partition ``other_leads`` into ``(loan_free, with_active_loan)``, preserving order."""
	if not other_leads:
		return [], []

	app_filters = {"docstatus": ("!=", 2), "lead_id": ("in", other_leads)}
	closed_states = terminal_states()
	if closed_states:
		app_filters["status"] = ("not in", closed_states)
	leads_with_loan = set(
		frappe.get_all(  # bank-scope-exempt: duplicate check must detect any active loan application on candidate leads
			"A2C Loan Application", filters=app_filters, pluck="lead_id", distinct=True
		)
	)
	loan_free = [other for other in other_leads if other not in leads_with_loan]
	with_active_loan = [other for other in other_leads if other in leads_with_loan]
	return loan_free, with_active_loan


def find_possible_duplicate_lead(
	lead_id: str,
	farmer_profile: str | None = None,
	consent_id: str | None = None,
	*,
	profiles: list[str] | None = None,
	other_leads: list[str] | None = None,
	respect_permissions: bool = False,
) -> str | None:
	"""Return another open lead with an active loan only when no loan-free open lead exists."""
	if other_leads is None:
		if profiles is None:
			profiles = _farmer_profiles_for_lead(farmer_profile, consent_id)
		other_leads = _find_open_leads_for_farmer(lead_id, profiles, respect_permissions=respect_permissions)
	loan_free, with_active_loan = _split_open_leads_by_loan(other_leads)
	if loan_free:
		return None
	return with_active_loan[0] if with_active_loan else None


def verify_lead_on_consent(lead_id):
	"""Verify a lead whose consent is approved and whose farmer data is fetched.

	Called when the data is fetched. A lead already verified, rejected, duplicate or on a
	loan stays where it is.

	Duplicate check for the same farmer (serialized under a FOR UPDATE lock on the
	farmer's profile rows so two concurrent verifications cannot both mark themselves
	Duplicate):
	- If another open lead exists with NO active loan application linked, this lead is
	  marked Duplicate instead of Verified and ``duplicate_of`` is recorded (no warning).
	- Otherwise, if another open lead exists with a linked active loan application,
	  verification continues and a warning is returned so the helpdesk agent can review
	  and reject or mark duplicate by hand.

	A lead that already has an agent (one they created, or a helpdesk gave it before
	verification) goes on to the assigned status for that agent.
	"""
	from oan_a2c.a2c_marketplace.permissions import assigned_status_for

	row = frappe.db.get_value(
		"A2C Lead", lead_id, ["status", "assigned_to", "farmer_profile", "consent_id"], as_dict=True
	)
	if not row or row.status != ACTIVE:
		return {}

	profiles = _farmer_profiles_for_lead(row.farmer_profile, row.consent_id)
	# Lock the farmer's profile rows in sorted order to serialize concurrent verifications
	# for the same farmer without deadlocking.
	for profile_name in profiles:
		frappe.db.get_value("A2C Farmer Profile", profile_name, "name", for_update=True)

	# Re-read the lead and other open leads under the farmer lock before deciding.
	row = frappe.db.get_value(
		"A2C Lead",
		lead_id,
		["status", "assigned_to", "farmer_profile", "consent_id"],
		as_dict=True,
		for_update=True,
	)
	if not row or row.status != ACTIVE:
		return {}

	other_leads = _find_open_leads_for_farmer(lead_id, profiles)
	warning = None
	duplicate_of = None
	if other_leads:
		loan_free, with_active_loan = _split_open_leads_by_loan(other_leads)

		if loan_free:
			duplicate_lead = loan_free[0]
			frappe.db.set_value("A2C Lead", lead_id, "duplicate_of", duplicate_lead)
			set_lead_status(
				lead_id,
				DUPLICATE,
				reason=_("duplicate of open lead {0}").format(duplicate_lead),
			)
			return {"status": DUPLICATE, "duplicate_of": duplicate_lead}

		if with_active_loan:
			duplicate_of = with_active_loan[0]
			warning = _("Possible duplicate of {0}, which already has a loan application.").format(
				duplicate_of
			)

	set_lead_status(lead_id, VERIFIED, reason=_("consent approved and farmer data fetched"))
	final_status = VERIFIED
	if row.assigned_to:
		final_status = assigned_status_for(row.assigned_to)
		set_lead_status(lead_id, final_status, reason=_("assigned to {0}").format(row.assigned_to))

	result = {"status": final_status}
	if warning:
		result["warning"] = warning
		result["duplicate_of"] = duplicate_of
	return result


def sync_lead_with_loan(loan_doc, method=None):
	"""Move the lead behind a loan to "Loan <the loan's workflow state>".

	A doc_events hook on A2C Loan Application's on_update (hooks.py), so the lead follows
	the loan however the loan is saved.

	The bank or Development Agent decides on the loan, so the lead follows it instead of
	taking a second call. The lead has one loan status per loan workflow state after the
	draft (lead_workflow.py), so a state added to the loan workflow is followed too. A lead
	that is not verified or already on a loan (rejected by a helpdesk, say) is left alone,
	and so is one on a loan status that no longer moves (a decided loan).

	Best-effort: a missing record or a failed write is logged and never fails the loan
	decision itself.
	"""
	lead_id = loan_doc.get("lead_id")
	if not lead_id:
		return

	if loan_doc.workflow_state not in pipeline_states():
		return
	target = lead_status_for_loan(loan_doc.workflow_state)
	if frappe.db.get_value("A2C Lead", lead_id, "status") not in (*VERIFIED_STATUSES, *loan_statuses()):
		return

	frappe.db.savepoint("lead_sync")
	try:
		set_lead_status(
			lead_id,
			target,
			reason=_("loan application {0} is {1}").format(
				loan_doc.name, loan_doc.stage_label or loan_doc.workflow_state
			),
		)
	except Exception:
		frappe.db.rollback(save_point="lead_sync")
		frappe.log_error(
			title=f"Lead sync failed | {lead_id}",
			message=f"Loan {loan_doc.name} is {loan_doc.workflow_state}; lead {lead_id} stayed put.\n"
			+ frappe.get_traceback(),
		)


def release_lead_to_verified(lead_id, reason=None):
	"""Move a lead back to Verified when its loan application moves to another lead,
	if the lead is in a loan status and has no other active loan application.

	Best-effort: matches sync_lead_with_loan (savepoint, rollback and log on failure).
	"""
	if not lead_id:
		return

	if frappe.db.get_value("A2C Lead", lead_id, "status") not in loan_statuses():
		return

	app_filters = {"lead_id": lead_id, "docstatus": ("!=", 2)}
	closed_states = terminal_states()
	if closed_states:
		app_filters["status"] = ("not in", closed_states)
	# bank-scope-exempt: checks whether the old lead still has any active application
	if frappe.db.exists("A2C Loan Application", app_filters):
		return

	frappe.db.savepoint("lead_release")
	try:
		set_lead_status(lead_id, VERIFIED, reason=reason)
	except Exception:
		frappe.db.rollback(save_point="lead_release")
		frappe.log_error(
			title=f"Lead release failed | {lead_id}",
			message=f"Could not move lead {lead_id} back to {VERIFIED}.\n" + frappe.get_traceback(),
		)


def notify_lead_event(lead_id, event, notification_type="Alert", **fields):
	"""Ring the bell of the lead's assigned agent for a lead-related webhook event.

	The wording is the bell Notification for `event` (see `oan_messaging/bell.py`). An
	unassigned lead has no one to tell, so it is a no-op. Best-effort, never raises, so an
	inbound webhook is not failed just because a notification could not be created.
	"""
	try:
		if not lead_id:
			return
		for_user = frappe.db.get_value("A2C Lead", lead_id, "assigned_to")
		if not for_user:
			return
		notify_bell(event, [for_user], frappe.get_doc("A2C Lead", lead_id), fields, notification_type)
	except Exception:
		# Notifications are non-critical; log and move on.
		frappe.logger().warning(f"Could not create Notification Log for lead {lead_id}")
