import re
import unicodedata
from typing import Annotated, Literal

import frappe  # pyright: ignore[reportMissingImports]
from frappe import _  # pyright: ignore[reportMissingImports]
from frappe.utils import flt  # pyright: ignore[reportMissingImports]
from pydantic import AfterValidator
from werkzeug.wrappers import Response

from oan_a2c.a2c_marketplace.permissions import (  # pyright: ignore[reportMissingTypeStubs]
	is_bank_active,
)


class FieldValidationError(frappe.ValidationError):
	"""A ValidationError that names the request field it is about.

	oan_auth_service's handle_api_errors returns ``details`` in the 400 envelope --
	the same shape as a schema (pydantic) failure -- so a client can show the message
	under the input that caused it instead of a bare error.

	For several fields at once, pass ``errors`` ({field: message}); ``field`` and the
	message are then those of the first entry.
	"""

	def __init__(self, message: str | None = None, field: str | None = None, errors: dict | None = None):
		if errors:
			field, message = next(iter(errors.items()))
		super().__init__(message)
		self.field = field
		self.details = errors or {field: message}


PERSON_NAME_MIN_LENGTH = 2
PERSON_NAME_MAX_LENGTH = 100
PERSON_NAME_CHARACTERS_ERROR = (
	"Full Name can contain only letters, spaces, hyphens, apostrophes and full stops"
)
# Besides letters and combining marks. U+2019 is the typographic apostrophe phone keyboards insert.
_PERSON_NAME_PUNCTUATION = frozenset(" '\u2019.-")


def _is_letter_or_mark(char: str) -> bool:
	# Unicode categories L* (letters) and M* (combining marks): the regex \p{L}\p{M},
	# which Python's re module does not support. Covers Ge'ez (Amharic, Tigrinya) and
	# every other script, not only A-Z.
	return unicodedata.category(char)[0] in ("L", "M")


def validate_person_name(value: str) -> str:
	"""Shared rule for a person's full name (A2C-566); returns the trimmed name.

	Used by the profile edit, team-member invite and edit, and A2C self-registration,
	so a name one of them accepts is never refused by another. Mirrors the UI's
	src/lib/validation/personName.ts, messages included, so the text the API returns
	is the text the form shows: letters from any script and combining marks, spaces,
	hyphens, apostrophes (' and U+2019) and full stops; first character a letter; 2 to
	100 characters after trimming.
	"""
	name = value.strip()
	if not name:
		raise ValueError("Full Name is required")
	if len(name) < PERSON_NAME_MIN_LENGTH:
		raise ValueError(f"Full Name must be at least {PERSON_NAME_MIN_LENGTH} characters")
	if len(name) > PERSON_NAME_MAX_LENGTH:
		raise ValueError(f"Full Name must be at most {PERSON_NAME_MAX_LENGTH} characters")
	if not _is_letter_or_mark(name[0]) or not all(
		_is_letter_or_mark(c) or c in _PERSON_NAME_PUNCTUATION for c in name
	):
		raise ValueError(PERSON_NAME_CHARACTERS_ERROR)
	return name


def _workflow_cache_key(doctype: str, modified: str | None = None) -> str:
	suffix = modified or "current"
	return f"oan_a2c:workflow:{doctype}:{suffix}"


def get_workflow_definition(doctype: str) -> dict | None:
	"""Return the active Workflow definition for `doctype`, cached by modified timestamp."""
	workflow_meta = frappe.db.get_value(
		"Workflow", {"document_type": doctype, "is_active": 1}, ["name", "modified"], as_dict=True
	)
	if not workflow_meta:
		return None

	cache_key = _workflow_cache_key(doctype, workflow_meta.modified)
	cached = frappe.cache().get_value(cache_key)
	if cached:
		return cached

	workflow = frappe.get_doc("Workflow", workflow_meta.name)
	data = {
		"name": workflow.name,
		"modified": workflow.modified,
		"states": [row.as_dict() for row in workflow.states],
		"transitions": [row.as_dict() for row in workflow.transitions],
	}
	frappe.cache().set_value(cache_key, data)
	return data


def get_workflow_state_names(doctype: str) -> tuple[str, ...]:
	workflow = get_workflow_definition(doctype)
	if not workflow:
		return ()
	return tuple(row["state"] for row in workflow["states"] if row.get("state"))


def get_workflow_initial_state(doctype: str) -> str | None:
	workflow = get_workflow_definition(doctype)
	if not workflow or not workflow["states"]:
		return None
	return workflow["states"][0].get("state")


def workflow_state_is_initial(doctype: str, state: str | None) -> bool:
	return bool(state) and state == get_workflow_initial_state(doctype)


def resolve_workflow_transition(doc, target_status: str, roles: list[str] | None = None) -> dict:
	"""Resolve a workflow transition for `doc` toward `target_status`.

	Returns a dict with:
	  - exists: any transition rows match current state + target state
	  - allowed: a matching row exists for one of `roles`
	  - action: the workflow action to apply when allowed
	  - transitions: all matching rows
	  - allowed_transitions: matching rows allowed for the caller
	"""
	current = doc.get("workflow_state") or doc.get("status")
	workflow = get_workflow_definition(doc.doctype)
	if not workflow:
		return {
			"exists": False,
			"allowed": False,
			"action": None,
			"transitions": [],
			"allowed_transitions": [],
		}

	matching = [
		row
		for row in workflow["transitions"]
		if row.get("state") == current and row.get("next_state") == target_status
	]
	if not matching:
		return {
			"exists": False,
			"allowed": False,
			"action": None,
			"transitions": [],
			"allowed_transitions": [],
		}

	if roles is None:
		roles = frappe.get_roles()
	role_set = set(roles)
	allowed = [row for row in matching if row.get("allowed") in role_set]
	return {
		"exists": True,
		"allowed": bool(allowed),
		"action": allowed[0].get("action") if allowed else None,
		"transitions": matching,
		"allowed_transitions": allowed,
	}


# The values the profile screen's gender list offers. Shared by the profile update and
# the team invite (A2C-565) so the two accept the same set.
GenderValue = Literal[
	"Male",
	"Female",
	"Other",
	"Transgender",
	"Genderqueer",
	"Non-Conforming",
	"Prefer not to say",
]


PersonName = Annotated[str, AfterValidator(validate_person_name)]


def assert_amount_within_product_range(amount, min_amount=None, max_amount=None):
	"""Reject a loan amount the chosen product cannot actually offer.

	The bound is per-product, so no request schema can express it -- a global
	`le=` only says what the platform permits, not what this bank offers. Shared by
	every path that attaches an amount to a product (the Development Agent's
	create_loan_application and the farmer's self-service create_application) so the
	two cannot drift.

	Args:
		amount: the requested/credit-information amount, already cast to a number.
		min_amount: product floor; falsy (None/0) means no floor.
		max_amount: product ceiling; falsy (None/0) means no ceiling.

	Raises:
		frappe.ValidationError: when the amount falls outside the product's range.
	"""
	amount = flt(amount)
	if max_amount and amount > flt(max_amount):
		frappe.throw(
			_("Requested amount exceeds the maximum of {0} for this product.").format(flt(max_amount)),
			frappe.ValidationError,
		)
	if min_amount and amount < flt(min_amount):
		frappe.throw(
			_("Requested amount is below the minimum of {0} for this product.").format(flt(min_amount)),
			frappe.ValidationError,
		)


def assert_product_selectable(loan_product, status, bank):
	"""Reject a loan product that cannot be chosen now: the write-side twin of the
	catalog rule in permissions.MARKETPLACE_PRODUCT_CONDITION.

	The one place that answers "is this product selectable" for the paths where a
	product is chosen: add_lead_credit_info, the A2C Credit Information doctype and
	the farmer's create_application.

	Args:
		loan_product: A2C Loan Product id.
		status: the product's status.
		bank: the product's bank.

	Raises:
		frappe.ValidationError: when the product or its bank is not Active.
	"""
	assert_product_active(loan_product, status)
	assert_product_bank_active(loan_product, bank=bank)


def assert_product_active(loan_product, status):
	"""Reject a loan product whose own status is not Active.

	The status is left out of the message on purpose: a farmer can name a product
	they cannot see, and Pending Approval / Rejected are the bank's business.
	"""
	if status != "Active":
		frappe.throw(_("Loan Product {0} is not active.").format(loan_product), frappe.ValidationError)


def assert_product_bank_active(loan_product, bank=None):
	"""Reject a loan product whose bank is not Active (In Review or Suspended).

	The catalog already hides these products, but the id can still be sent
	directly, or have been picked before the bank was suspended -- which is why
	create_loan_application checks this on its own: the product was chosen earlier.

	Args:
		loan_product: A2C Loan Product id.
		bank: the product's bank, when the caller already has it.

	Raises:
		frappe.ValidationError: when the bank is missing or not Active.
	"""
	if bank is None:
		bank = frappe.db.get_value("A2C Loan Product", loan_product, "bank")
	if not is_bank_active(bank):
		frappe.throw(
			_("This bank is not active, so its loan products cannot be selected."),
			frappe.ValidationError,
		)


def file_download_response(file_doc, inline: bool = False) -> Response:
	"""Stream a File doc back as a raw HTTP response.

	The `oan_auth_service` route wrapper only passes a werkzeug `Response` through
	untouched; Frappe's `response.type = "download"` is ignored and the body becomes
	the JSON `null`.
	"""
	import mimetypes
	from urllib.parse import quote

	filename = file_doc.file_name or "download"
	# Raw bytes: pass empty encodings to bypass text decoding in File.get_content(),
	# which corrupts binary files once re-encoded for the response.
	content = file_doc.get_content(encodings=())
	if isinstance(content, str):
		content = content.encode()
	disposition = "inline" if inline else "attachment"
	# The plain `filename=` is for clients that ignore the RFC 5987 `filename*=` form.
	ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)
	response = Response(
		content,
		content_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
		headers={
			"Content-Disposition": f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
		},
	)
	# The route wrapper adds this to the responses it builds, not to one returned as is.
	if req_id := getattr(frappe.local, "request_id", None):
		response.headers["X-Request-Id"] = req_id
	return response


def check_status_transition(doc, target_status):
	"""Refuse a workflow move of `doc` to `target_status` that would fail, writing nothing.

	Raises frappe.ValidationError if no transition leads there from the current state
	(mirroring the old imperative "status is locked" / "invalid status" errors),
	frappe.PermissionError if the caller's roles may not take it, and the doctype's own
	prerequisite errors. Returns the workflow action, or None if `doc` is already in
	`target_status`.
	"""
	current = doc.get("workflow_state") or doc.get("status")
	if current == target_status:
		return None

	transition = resolve_workflow_transition(doc, target_status, roles=frappe.get_roles())
	if not transition["exists"]:
		frappe.throw(
			_("Cannot change status from '{0}' to '{1}'.").format(current, target_status),
			frappe.ValidationError,
		)
	if not transition["allowed"]:
		frappe.throw(
			_("You are not allowed to change status from '{0}' to '{1}'.").format(current, target_status),
			frappe.PermissionError,
		)

	# The workflow engine (apply_workflow) and the db_set mirror in apply_status_transition
	# both BYPASS Document.before_save, so the doctype's own submission gate never runs on
	# this path. Enforce the business prerequisites here, before the transition.
	if doc.doctype == "A2C Loan Application" and target_status == "In Transition":
		doc._enforce_submission_prerequisites()

	return transition["action"]


def apply_status_transition(doc, target_status):
	"""
	Move `doc` to `target_status` through its workflow.

	check_status_transition resolves the workflow action for (current_state ->
	target_status) and refuses an illegal or unauthorised one; apply_workflow then
	applies it. No-op if already in the target state.
	"""
	from frappe.model.workflow import apply_workflow

	action = check_status_transition(doc, target_status)
	if action is None:
		return doc

	doc = apply_workflow(doc, action)

	# apply_workflow moves `workflow_state` but not the separate `status` Select field that the
	# rest of the app (lists, summaries, filters) reads. Mirror the new state onto `status` so
	# the two stay in lockstep. update_modified is left default so the change is timestamped.
	if doc.get("status") != doc.workflow_state:
		doc.db_set("status", doc.workflow_state)

	return doc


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


def verify_lead_on_consent(lead_id):
	"""Verify a lead whose consent is approved and whose farmer data is fetched.

	Called when the data is fetched. A lead already verified, rejected or on a loan stays
	where it is. A lead that already has an agent (one they created, or a helpdesk gave it
	before verification) goes on to the assigned status for that agent.
	"""
	from oan_a2c.a2c_marketplace.lead_status import ACTIVE, VERIFIED
	from oan_a2c.a2c_marketplace.permissions import assigned_status_for

	status, assigned_to = frappe.db.get_value("A2C Lead", lead_id, ["status", "assigned_to"])
	if status != ACTIVE:
		return
	set_lead_status(lead_id, VERIFIED, reason=_("consent approved and farmer data fetched"))
	if assigned_to:
		set_lead_status(
			lead_id, assigned_status_for(assigned_to), reason=_("assigned to {0}").format(assigned_to)
		)


def sync_lead_with_loan(loan_doc, method=None):
	"""Move the lead behind a loan to the status of the loan's archetype state.

	A doc_events hook on A2C Loan Application's on_update (hooks.py), so the lead follows
	the loan however the loan is saved.

	The bank or Development Agent decides on the loan, so the lead follows it instead of
	taking a second call: In Transition puts the lead In Review, Completed Disbursed,
	Rejected Loan Rejected. A lead that is not verified or already on a loan (rejected by
	a helpdesk, say) is left alone.

	Best-effort: a missing record or a failed write is logged and never fails the loan
	decision itself.
	"""
	lead_id = loan_doc.get("lead_id")
	if not lead_id:
		return

	from oan_a2c.a2c_marketplace.lead_status import (
		LEAD_STATUS_BY_LOAN_STATE,
		LOAN_STATUSES,
		VERIFIED_STATUSES,
	)

	target = LEAD_STATUS_BY_LOAN_STATE.get(loan_doc.workflow_state)
	if not target:
		return
	if frappe.db.get_value("A2C Lead", lead_id, "status") not in (*VERIFIED_STATUSES, *LOAN_STATUSES):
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


def notify_lead_event(lead_id, subject, message=None, notification_type="Alert"):
	"""Create a persistent Notification Log for a lead-related webhook event.

	Targets the lead's assigned agent (falls back to no-op if unassigned) so the
	event shows up in the recipient's notification bell. This both persists to the
	DB and pushes realtime via Frappe's Notification Log, so the bell updates live
	and survives a reload.

	Best-effort: never raises, so an inbound webhook is not failed just because a
	notification could not be created.
	"""
	try:
		if not lead_id:
			return
		for_user = frappe.db.get_value("A2C Lead", lead_id, "assigned_to")
		if not for_user:
			# No assigned agent to notify; nothing to do.
			return
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": for_user,
				"type": notification_type,
				"subject": subject,
				"email_content": message or subject,
				"document_type": "A2C Lead",
				"document_name": lead_id,
			}
		).insert(ignore_permissions=True)
	except Exception:
		# Notifications are non-critical; log and move on.
		frappe.logger().warning(f"Could not create Notification Log for lead {lead_id}")
