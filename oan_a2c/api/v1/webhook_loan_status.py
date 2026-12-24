"""Loan status updates a bank reports from its own system.

The bank names the application by its own id (`loan_application_id`), which is kept as the
A2C Loan Application's `external_id`. The first report of an id records the application;
a later report with anything changed updates it, and every change is written to the
application's audit trail. The lead behind the application follows its status.
"""

import frappe
from frappe import _
from frappe.utils import sanitize_html
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	api_doc,
	handle_api_errors,
	require_permission,
	success_response,
	validate_request,
)
from pydantic import BaseModel, Field, model_validator

from oan_a2c.a2c_marketplace.doctype_schemas import MAX_QUERY_AMOUNT, MAX_TENURE_MONTHS
from oan_a2c.a2c_marketplace.lead_status import lead_status_for_loan
from oan_a2c.a2c_marketplace.loan_workflow import draft_state, entry_state, loan_states
from oan_a2c.a2c_marketplace.permissions import get_user_bank
from oan_a2c.a2c_marketplace.stages import resolve_bank_stage
from oan_a2c.api.auth import user_display_email
from oan_a2c.api.utils import apply_status_transition

route = prefixed("/api")

MAX_BULK_UPDATES = 100
# A status code like LOAN_APPLICATION_IN_REVIEW names the workflow state "In Review".
STATUS_CODE_PREFIXES = ("LOAN_APPLICATION_", "LOAN_")


class LoanDetails(BaseModel):
	amount: float = Field(..., gt=0, le=MAX_QUERY_AMOUNT)
	tenure: int | None = Field(None, ge=1, le=MAX_TENURE_MONTHS, description="In months.")
	# Not MAX_INTEREST_RATE: that bounds what the catalogue offers, and this is the rate the
	# bank actually lent at.
	interest: float | None = Field(None, ge=0, le=100, description="Yearly rate, in percent.")
	purpose: str | None = Field(None, max_length=1000)


class LoanStatusUpdate(BaseModel):
	loan_application_id: str = Field(..., min_length=1, max_length=140, description="The bank's own id.")
	farmer_id: str = Field(..., min_length=1, max_length=140)
	lead_id: str | None = Field(
		None, max_length=140, description="Defaults to the farmer's latest lead, found by farmer_id."
	)
	bank: str | None = Field(None, max_length=140, description="Defaults to the caller's bank.")
	loan_details: LoanDetails
	status: str = Field(
		...,
		min_length=1,
		max_length=140,
		description=(
			"A loan workflow state, as a code (LOAN_APPLICATION_IN_REVIEW, LOAN_APPROVED, LOAN_REJECTED, "
			"LOAN_DISBURSED) or by name, or one of the bank's stages by id, external code or label."
		),
	)


class LoanStatusUpdateRequest(BaseModel):
	"""One update as the body itself, or several under `applications`."""

	applications: list[LoanStatusUpdate] = Field(..., min_length=1, max_length=MAX_BULK_UPDATES)
	single: bool = False

	@model_validator(mode="before")
	@classmethod
	def wrap_single_update(cls, data):
		if isinstance(data, dict) and "applications" not in data:
			return {"applications": [data], "single": True}
		return data


@route(
	"/v1/webhooks/loan-applications",
	methods=("POST",),
	auth=("jwt", "api_key"),
	summary="Receive loan application status updates",
	tier="bank-partner-standard",
)
@validate_request(LoanStatusUpdateRequest)
@handle_api_errors
@api_doc(summary="Receive loan application status updates", tags=["Inbound Webhooks"])
@require_permission("A2C Loan Application", "create")
@require_permission("A2C Loan Application", "write")
def receive_loan_status(**kwargs):
	"""
	Webhook a bank calls to report the status of loan applications from its own system, one
	or in bulk (up to 100 under `applications`).

	Authentication accepts a Bearer JWT (Keycloak/IAM) or, during transition, the bank
	service user's Frappe API key/secret (`auth=("jwt", "api_key")`). The caller needs
	create and write on A2C Loan Application. A user bound to a bank reports for that bank only.

	`status` is resolved against the A2C Loan Application Workflow and the bank's stages, so
	a state added to the workflow, or a stage the bank adds, is accepted with no change here.

	Each update is matched on (bank, loan_application_id):
	  - new: the application is recorded and moved to the reported status. It is filed
	    against `lead_id`, else the farmer's latest lead (by `farmer_id`), else no lead: a
	    bank may report a loan the farmer never came through a lead for;
	  - known, something changed: the details and status are updated, and an audit event
	    records the change;
	  - known, nothing changed: left alone.
	The lead follows the application to "Loan <state>" (a2c_marketplace.lead_workflow.sync_lead_with_loan).

	Updates are applied one by one: a failed one is reported in its result and does not
	stop the others. A single update that fails answers with its error.
	"""
	# `**kwargs`, not the two names: Frappe passes only the body keys the signature accepts,
	# so a single update sent as the body itself would arrive empty.
	applications, single = kwargs["applications"], kwargs.get("single", False)

	results = []
	for update in applications:
		# Frappe commits a POST that returns normally, and handle_api_errors returns the error
		# envelope without rolling back, so each update's writes go back together.
		frappe.db.savepoint("loan_status_update")
		try:
			results.append({"status": "success", **_apply_update(update)})
		except Exception as e:
			frappe.db.rollback(save_point="loan_status_update")
			if single:
				raise
			frappe.local.message_log = []
			results.append(
				{
					"status": "error",
					"external_id": update["loan_application_id"],
					"message": str(e) or e.__class__.__name__,
				}
			)

	if single:
		results[0].pop("status")
		return success_response(data=results[0], message=_("Loan status recorded."))

	failed = sum(r["status"] == "error" for r in results)
	return success_response(
		data=results,
		message=_("{0} of {1} loan status updates recorded.").format(len(results) - failed, len(results)),
	)


def _apply_update(update: dict) -> dict:
	"""Record or update one bank-reported application, log it, then move it through the workflow."""
	external_id = update["loan_application_id"]
	farmer_id = update["farmer_id"]

	# The caller's own bank, or the one an unbound caller names.
	own_bank = get_user_bank()
	if own_bank and update.get("bank") and update["bank"] != own_bank:
		frappe.throw(_("You can only report applications of your own bank."), frappe.PermissionError)
	bank = own_bank or update.get("bank")
	if not bank:
		frappe.throw(_("bank is required"), frappe.MandatoryError)
	if not frappe.db.exists("A2C Participating Bank", bank):
		frappe.throw(_("Bank {0} not found").format(bank), frappe.DoesNotExistError)

	# The workflow state the status names (by code or name), else the bank's stage.
	reported = update["status"].strip()
	name_from_code = reported.upper()
	for prefix in STATUS_CODE_PREFIXES:
		name_from_code = name_from_code.removeprefix(prefix)
	name_from_code = name_from_code.replace("_", " ").lower()
	state = next((s for s in loan_states() if s.lower() in (reported.lower(), name_from_code)), None)
	resolved = resolve_bank_stage(bank, state or reported)
	state = resolved["archetype_state"]
	if state == draft_state():
		frappe.throw(_("A bank cannot report an application as {0}.").format(state), frappe.ValidationError)

	name = frappe.db.get_value(
		"A2C Loan Application", {"bank": bank, "external_id": external_id}, "name", for_update=True
	)
	if name:
		doc = frappe.get_doc("A2C Loan Application", name)
		before = doc.as_dict()
		probe = frappe._dict(before)
		_set_details(probe, update, state)
		changes = [
			doc.meta.get_label(field)
			for field in (
				"farmer_id",
				"requested_amount",
				"approved_amount",
				"tenure_months",
				"interest_rate",
				"loan_reason",
			)
			if (probe.get(field) or None) != (before.get(field) or None)
		]
		status_changed = doc.status != state or doc.stage_label != resolved["stage_label"]
		if not changes and not status_changed:
			return _result(doc, "unchanged")
		# An application at a terminal state is submitted.
		if doc.docstatus != 0:
			frappe.throw(
				_("Loan application {0} is already {1} and can no longer change.").format(
					external_id, doc.stage_label or doc.status
				),
				frappe.ValidationError,
			)
		outcome = "updated"
	else:
		doc = frappe.new_doc("A2C Loan Application")
		lead_id = update.get("lead_id")
		if lead_id:
			if not frappe.db.exists("A2C Lead", lead_id):
				frappe.throw(_("Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
		else:
			profiles = frappe.get_all("A2C Farmer Profile", filters={"farmer_id": farmer_id}, pluck="name")
			lead_id = profiles and frappe.db.get_value(
				"A2C Lead", {"farmer_profile": ("in", profiles)}, "name", order_by="creation desc"
			)

		lead = (
			frappe.db.get_value(
				"A2C Lead",
				lead_id,
				["farmer_profile", "first_name", "last_name", "phone_number", "email", "consent_id"],
				as_dict=True,
			)
			if lead_id
			else frappe._dict()
		)
		profile_name = lead.farmer_profile or frappe.db.get_value(
			"A2C Farmer Profile", {"farmer_id": farmer_id}, "name", order_by="creation desc"
		)
		profile = (
			frappe.db.get_value(
				"A2C Farmer Profile",
				profile_name,
				["first_name", "last_name", "phone_number", "email", "fayda_id", "consent_id"],
				as_dict=True,
			)
			if profile_name
			else frappe._dict()
		)
		first_name = profile.first_name or lead.first_name
		last_name = profile.last_name or lead.last_name
		if not first_name or not last_name:
			frappe.throw(
				_("Farmer {0} has no name on record; complete their profile first.").format(farmer_id),
				frappe.ValidationError,
			)

		doc.update(
			{
				"external_id": external_id,
				"bank": bank,
				"lead_id": lead_id or None,
				"farmer_profile": profile_name,
				"fayda_id": profile.fayda_id,
				"consent_id": profile.consent_id or lead.consent_id,
				"first_name": first_name,
				"last_name": last_name,
				"phone_number": profile.phone_number or lead.phone_number,
				"email": profile.email or lead.email,
				"status": draft_state(),
			}
		)
		changes = None
		status_changed = True
		outcome = "created"

	_set_details(doc, update, state)
	# The stage is saved before the moves: apply_workflow reloads the document from the db.
	doc.stage_id = resolved["stage_id"]
	doc.stage_label = resolved["stage_label"]
	doc.flags.ignore_permissions = True
	if name:
		doc.save()
	else:
		doc.insert()

	# The bank decided in its own system, so the workflow's role gates (a bank agent moves
	# it, a development agent or farmer submits it) are passed as Administrator, the way
	# set_lead_status moves a lead: submitted first if still a draft, then to the state.
	actor = frappe.session.user
	form_dict = frappe.local.form_dict
	frappe.set_user("Administrator")  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
	try:
		if doc.status == draft_state():
			doc = apply_status_transition(doc, entry_state())
		doc = apply_status_transition(doc, state)
	finally:
		frappe.set_user(actor)  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
		frappe.local.form_dict = form_dict

	# The audit trail: what was received, or what changed.
	if changes is None:
		title = _("Application Received")
		description = _("Reported by the bank as {0}").format(resolved["stage_label"])
	elif status_changed:
		title = _("Status Updated")
		description = _("Changed to {0}").format(resolved["stage_label"])
		if changes:
			description += "\n" + _("Also updated {0}").format(", ".join(changes))
	else:
		title = _("Details Updated")
		description = _("Updated {0}").format(", ".join(changes))
	description += "\n" + _("External ID: {0}").format(external_id)
	actor_label = user_display_email(frappe.session.user)
	if actor_label:
		description += f"\nUpdated by: {actor_label}"

	audit_event = frappe.new_doc("A2C Loan Application Audit Event")
	audit_event.loan_application = doc.name
	audit_event.bank = doc.bank
	audit_event.event_type = "Status Changed" if status_changed else "Details Updated"
	audit_event.event_title = title
	audit_event.event_description = description
	# Append-only audit trail; the service user may not hold create on it.
	audit_event.insert(ignore_permissions=True)

	return _result(doc, outcome)


def _set_details(doc, update: dict, state: str) -> None:
	"""Copy the reported loan details onto the application (or a dict standing in for it)."""
	details = update["loan_details"]
	doc.farmer_id = update["farmer_id"]
	doc.loan_amount = doc.requested_amount = details["amount"]
	# At a Success-styled state (Approved, Disbursed) the amount is the one the bank lends.
	if frappe.get_cached_value("Workflow State", state, "style") == "Success":
		doc.approved_amount = details["amount"]
	if details.get("tenure") is not None:
		doc.tenure_months = details["tenure"]
	if details.get("interest") is not None:
		doc.interest_rate = details["interest"]
	if details.get("purpose") is not None:
		doc.loan_reason = sanitize_html(details["purpose"])


def _result(doc, outcome: str) -> dict:
	result = {
		"outcome": outcome,
		"external_id": doc.external_id,
		"loan_application": doc.name,
		"lead_id": doc.lead_id,
		"application_status": doc.stage_label or doc.status,
	}
	if doc.lead_id:
		lead_status = frappe.db.get_value("A2C Lead", doc.lead_id, "status")
		result["lead_status"] = lead_status
		# The lead follows only once verified; one still in the funnel stays where it is.
		result["lead_status_updated"] = lead_status == lead_status_for_loan(doc.status)

		sibling_apps = frappe.get_list(
			"A2C Loan Application",
			filters={"lead_id": doc.lead_id},
			fields=["name", "external_id"],
		)
		distinct_names = sorted({a["name"] for a in sibling_apps if a.get("name")})
		distinct_external_ids = sorted({a["external_id"] for a in sibling_apps if a.get("external_id")})
		has_mismatch = len(distinct_names) > 1 or len(distinct_external_ids) > 1
		result["application_id_mismatch"] = has_mismatch
		if has_mismatch:
			result["conflicting_application_ids"] = sorted(
				{a["external_id"] or a["name"] for a in sibling_apps if a["name"] != doc.name}
			)
	return result
