"""Loan status updates a bank reports from its own system.

The bank names the application by its own id (`loan_application_id`), which is kept as the
A2C Loan Application's `external_id`. The first report of an id records the application;
a later report with anything changed updates it, and every change is written to the
application's audit trail. The lead behind the application follows its status.
"""

from functools import wraps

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
from oan_a2c.a2c_marketplace.farmer_identity import find_profiles_by_fayda_id
from oan_a2c.a2c_marketplace.lead_status import (
	VERIFIED_STATUSES,
	lead_status_for_loan,
	loan_statuses,
	terminal_lead_statuses,
)
from oan_a2c.a2c_marketplace.loan_workflow import (
	DEFAULT_STATES,
	LOAN_SNAPSHOT_FIELDS,
	draft_state,
	entry_state,
	loan_states,
	terminal_states,
)
from oan_a2c.a2c_marketplace.permissions import get_user_bank
from oan_a2c.a2c_marketplace.stages import resolve_bank_stage
from oan_a2c.api.auth import user_display_email
from oan_a2c.api.utils import apply_status_transition
from oan_a2c.api.v1.consent.openg2p_client import OpenG2PClient
from oan_a2c.openagrinet_access_to_credit.doctype.a2c_consent_request.a2c_consent_request import (
	get_lead_unexpired_data_consent,
)

route = prefixed("/api")

MAX_BULK_UPDATES = 100
# The only values `status` takes, matched exactly: one code per workflow state after the draft.
STATUS_CODES = {
	f"LOAN_APPLICATION_{state.replace(' ', '_').upper()}": state for state, *_rest in DEFAULT_STATES[1:]
}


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
		None,
		max_length=140,
		description="Optional lead id. It must be a verified lead of this farmer.",
	)
	loan_details: LoanDetails
	status: str = Field(
		...,
		min_length=1,
		max_length=140,
		description="The loan's state, as one of the listed codes, matched exactly.",
		json_schema_extra={"enum": list(STATUS_CODES)},
	)
	stage_id: str | None = Field(
		None,
		max_length=140,
		description=(
			"Optional: the `stage_id` of one of the bank's own pipeline stages within `status`. Without "
			"it an application already in that state keeps its stage."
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


def _as_str(value) -> str:
	if value is None:
		return ""
	return value if isinstance(value, str) else str(value)


def _audit_validation_errors(func):
	"""Record Rejected audit events when @validate_request rejects the payload before the loop."""

	@wraps(func)
	def wrapper(*args, **kwargs):
		res = func(*args, **kwargs)
		if isinstance(res, dict) and res.get("status") == "error" and res.get("code") == "VALIDATION_ERROR":
			_record_validation_rejections(kwargs, res)
		return res

	return wrapper


def _resolve_invalid_target(bank: str | None, item: dict) -> tuple[str | None, str | None]:
	"""Resolve which application or lead an Invalid webhook event belongs to.

	Matches an existing application by (bank, stripped external_id); else falls back to the
	reported lead_id only if it exists and belongs to the reported farmer_id.
	"""
	ext_id = _as_str(item.get("loan_application_id")).strip()
	if bank and ext_id:
		app_row = frappe.db.get_value(
			"A2C Loan Application",
			{"bank": bank, "external_id": ext_id},
			["name", "lead_id"],
			as_dict=True,
		)
		if app_row:
			return app_row.get("name"), app_row.get("lead_id")

	reported_lead = _as_str(item.get("lead_id")).strip()
	farmer_id = _as_str(item.get("farmer_id")).strip()
	if reported_lead and frappe.db.exists("A2C Lead", reported_lead):
		lead_farmer = _lead_farmer_id(reported_lead)
		if farmer_id and lead_farmer == farmer_id:
			return None, reported_lead

	return None, None


def _record_validation_rejections(params: dict, res: dict) -> None:
	try:
		bank = get_user_bank()
	except Exception:
		bank = None

	raw = {k: v for k, v in params.items() if k != "cmd"}
	is_bulk = isinstance(raw.get("applications"), list)
	items = raw["applications"] if is_bulk else [raw]
	if not items:
		items = [raw]

	details = res.get("details")
	detail_pairs = [(str(k), str(v)) for k, v in details.items()] if isinstance(details, dict) else []
	has_any_indexed = any(field.startswith("applications.") for field, _msg in detail_pairs)

	for idx, item in enumerate(items):
		if not isinstance(item, dict):
			item = {"raw_item": item}
		prefix = f"applications.{idx}."
		matched = [
			f"{field}: {msg}"
			for field, msg in detail_pairs
			if field.startswith(prefix) or (not is_bulk and field.startswith("applications.0."))
		]
		if is_bulk and has_any_indexed and not matched:
			continue
		err = "; ".join(matched) if matched else (res.get("message") or _("Validation failed"))
		app_name, lead_name = _resolve_invalid_target(bank, item)
		_write_webhook_audit(
			bank,
			item,
			outcome="invalid",
			event_type="Invalid",
			event_title=_("Invalid update from bank"),
			event_description=err,
			error_message=err,
			meta={"loan_application": app_name, "lead": lead_name},
		)


@route(
	"/v1/webhooks/loan-applications",
	methods=("POST",),
	auth=("jwt", "api_key"),
	summary="Receive loan application status updates",
	tier="bank-partner-standard",
)
@_audit_validation_errors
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
	create and write on A2C Loan Application and be bound to a bank by a User Permission; the
	report is filed for that bank only.

	`status` is one of STATUS_CODES, exactly. A bank's own stage inside that state is named
	in `stage_id`, and nowhere else.

	Only a verified lead can be named. A farmer_id that differs from the farmer A2C has for
	an existing loan, or a lead_id that differs from the lead A2C has for an existing loan,
	is refused as Invalid (the loan is never moved).

	Unless the reported lead already carries the `farmer_id`, the farmer registry says whose
	Fayda ID it is, and the profiles holding that Fayda ID take the `farmer_id`. A farmer we
	hold no profile of is refused if the registry does not have them either. Until the farmer consents, the application carries their name and farmer id,
	not their Fayda ID or contact details from their profile.

	Each update is matched on (bank, loan_application_id). Farmer and lead selection is
	decided by `_resolve_farmer_and_lead`:
	  - new: the application is recorded and moved to the reported status;
	  - known, something changed: the details and status are updated, and an audit event
	    records the change;
	  - known, nothing changed: left alone.
	The lead follows the application to "Loan <state>" (a2c_marketplace.lead_workflow.sync_lead_with_loan).

	Each accepted update carries `warnings`, a list of {code, message}, saying where what was
	stored differs from what was sent (_warnings). A refused one is an error, not a warning.

	Updates are applied one by one: a failed one is reported in its result and does not
	stop the others. A single update that fails answers with its error.
	"""
	# `**kwargs`, not the two names: Frappe passes only the body keys the signature accepts,
	# so a single update sent as the body itself would arrive empty.
	applications, single = kwargs["applications"], kwargs.get("single", False)
	bank = get_user_bank()
	if not bank:
		frappe.throw(_("Only a bank's own user can report loan status."), frappe.PermissionError)

	results = []
	for update in applications:
		meta = {}
		# Each item runs inside a savepoint so a failed item's writes roll back together.
		# In single mode handle_api_errors rolls back the whole request transaction when the
		# exception propagates, so commit the rejected audit event before re-raising.
		frappe.db.savepoint("loan_status_update")
		try:
			res = _apply_update(update, meta)
		except Exception as e:
			frappe.db.rollback(save_point="loan_status_update")
			err = str(e) or e.__class__.__name__
			app_name = meta.get("loan_application")
			lead_name = meta.get("lead")
			if not app_name or not frappe.db.exists("A2C Loan Application", app_name):
				app_name, fallback_lead = _resolve_invalid_target(bank, update)
				lead_name = lead_name or fallback_lead
			meta["loan_application"] = app_name
			meta["lead"] = lead_name
			_write_webhook_audit(
				bank,
				update,
				outcome="invalid",
				event_type="Invalid",
				event_title=_("Invalid update from bank"),
				event_description=err,
				error_message=err,
				meta=meta,
			)
			if single:
				frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
				raise
			frappe.local.message_log = []
			results.append(
				{
					"status": "error",
					"external_id": update["loan_application_id"],
					"message": err,
				}
			)
		else:
			if res["outcome"] == "unchanged":
				_write_webhook_audit(
					bank,
					update,
					outcome="unchanged",
					event_type="Details Updated",
					event_title=_("No Change"),
					event_description=_("Reported by the bank as {0} with no changes").format(
						res.get("application_status") or update.get("status")
					),
					meta=meta,
				)
			results.append({"status": "success", **res})

	if single:
		results[0].pop("status")
		return success_response(data=results[0], message=_("Loan status recorded."))

	failed = sum(r["status"] == "error" for r in results)
	return success_response(
		data=results,
		message=_("{0} of {1} loan status updates recorded.").format(len(results) - failed, len(results)),
	)


def _apply_update(update: dict, meta: dict | None = None, _retrying_duplicate: bool = False) -> dict:
	"""Record or update one bank-reported application, log it, then move it through the workflow."""
	if meta is None:
		meta = {}
	external_id = update["loan_application_id"].strip()
	if not external_id:
		frappe.throw(_("loan_application_id cannot be blank."), frappe.ValidationError)
	farmer_id = update["farmer_id"]

	bank = get_user_bank()

	state = STATUS_CODES.get(update["status"])
	if not state:
		frappe.throw(
			_("Invalid status '{0}'. Allowed values: {1}").format(update["status"], ", ".join(STATUS_CODES)),
			frappe.ValidationError,
		)

	reported_lead = update.get("lead_id")
	if reported_lead and not frappe.db.exists("A2C Lead", reported_lead):
		frappe.throw(_("Lead {0} not found").format(reported_lead), frappe.DoesNotExistError)
	# Peek without locking so we can acquire locks in the global order:
	# farmer profiles (sorted) -> leads (sorted) -> loan application.
	existing_peek = frappe.db.get_value(
		"A2C Loan Application",
		{"bank": bank, "external_id": external_id},
		["name", "lead_id"],
		as_dict=True,
	)
	meta["loan_application"] = existing_peek.name if existing_peek else None
	# A refusal below is logged against the lead it is about.
	if reported_lead:
		meta["lead"] = reported_lead
		if not _is_verified_lead(reported_lead):
			frappe.throw(_("Lead {0} is not verified").format(reported_lead), frappe.ValidationError)
	profiles = _farmer_profiles(farmer_id, reported_lead)

	# 1. Lock farmer profile rows sorted by name.
	_lock_farmer_profiles(profiles)
	# 2. Lock known lead rows sorted by name before locking any loan application.
	for lid in sorted(
		lid for lid in (reported_lead, existing_peek.lead_id if existing_peek else None) if lid
	):
		frappe.db.get_value("A2C Lead", lid, "name", for_update=True)
	# 3. Lock and re-read the loan application row under the profile and lead locks.
	name = frappe.db.get_value(
		"A2C Loan Application", {"bank": bank, "external_id": external_id}, "name", for_update=True
	)
	meta["loan_application"] = name

	# No match on external_id yet: if the bank explicitly sent a valid lead that already holds
	# an A2C-created application for this bank with a blank external_id, bind to it instead of
	# creating a duplicate.
	linked = False
	if not name and reported_lead and _lead_farmer_id(reported_lead) == farmer_id:
		name = _find_unbound_application(reported_lead, bank)
		linked = bool(name)

	existing_doc = frappe.get_doc("A2C Loan Application", name) if name else None
	resolved_lead = _resolve_farmer_and_lead(farmer_id, reported_lead, existing_doc, profiles, meta)

	old_lead_id = existing_doc.lead_id if existing_doc else None
	if existing_doc:
		doc = existing_doc
		meta["loan_application"] = doc.name
		before = doc.as_dict()
		if not doc.external_id:
			doc.external_id = external_id
		if (resolved_lead or None) != (doc.lead_id or None):
			doc.update(_farmer_fields(farmer_id, resolved_lead, profiles, name))
		probe = frappe._dict(doc.as_dict())
		_set_details(probe, update, state)
		changes = [
			doc.meta.get_label(field)
			for field in (
				"external_id",
				"farmer_id",
				"lead_id",
				"requested_amount",
				"approved_amount",
				"tenure_months",
				"interest_rate",
				"loan_reason",
			)
			if (probe.get(field) or None) != (before.get(field) or None)
		]
		resolved = _resolve_stage(bank, state, update.get("stage_id"), doc)
		status_changed = doc.status != state or doc.stage_label != resolved["stage_label"]
		if not changes and not status_changed:
			res = _result(doc, "unchanged")
			meta["application_id_mismatch"] = bool(res.get("application_id_mismatch"))
			res["warnings"] = meta["warnings"] = _warnings(update, doc, res, old_lead_id=old_lead_id)
			return res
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
		doc.update(
			{
				"external_id": external_id,
				"bank": bank,
				"status": draft_state(),
				"lead_assigned_by_a2c": 0 if reported_lead else 1,
				**_farmer_fields(farmer_id, resolved_lead, profiles),
			}
		)
		resolved = _resolve_stage(bank, state, update.get("stage_id"))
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
		frappe.db.savepoint("webhook_insert")
		try:
			doc.insert()
		except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
			frappe.db.rollback(save_point="webhook_insert")
			if not _retrying_duplicate and frappe.db.get_value(
				"A2C Loan Application", {"bank": bank, "external_id": external_id}, "name"
			):
				return _apply_update(update, meta, _retrying_duplicate=True)
			raise
	meta["loan_application"] = doc.name
	bank_overwritten_from = doc.flags.get("bank_overwritten_from")
	meta["bank_overwritten"] = bool(bank_overwritten_from)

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
	if bank_overwritten_from:
		description += "\n" + _("Bank overwritten from {0} to {1} by loan product").format(
			bank_overwritten_from, doc.bank
		)
	actor_label = user_display_email(frappe.session.user)
	if actor_label:
		description += f"\nUpdated by: {actor_label}"

	res = _result(doc, outcome)
	meta["application_id_mismatch"] = bool(res.get("application_id_mismatch"))
	res["warnings"] = meta["warnings"] = _warnings(
		update,
		doc,
		res,
		old_lead_id=old_lead_id,
		linked=linked,
	)

	_write_webhook_audit(
		doc.bank,
		update,
		outcome=outcome,
		event_type="Status Changed" if status_changed else "Details Updated",
		event_title=title,
		event_description=description,
		loan_snapshot=frappe.as_json(_loan_snapshot(doc, before if name else None)),
		meta=meta,
	)
	return res


def _warnings(
	update: dict,
	doc,
	res: dict,
	old_lead_id: str | None = None,
	linked: bool = False,
) -> list[dict]:
	"""Where what was stored differs from what the bank sent, in words for the bank.

	`old_lead_id` is the lead the application was on before this update. The bank is told what
	happened to its loan only: never another farmer's or bank's data.
	"""
	found = []

	def warn(code: str, message: str) -> None:
		found.append({"code": code, "message": message})

	loan = doc.external_id
	farmer_id = update["farmer_id"]
	lead = doc.lead_id or None
	lead_changed = lead != (old_lead_id or None)

	if update["loan_application_id"] != loan:
		warn("loan_id_trimmed", _("Spaces around the loan id were removed: it is saved as {0}.").format(loan))
	if linked:
		warn(
			"linked_to_existing_application",
			_("Loan {0} was attached to application {1}, already open on lead {2}.").format(
				loan, doc.name, lead
			),
		)
	if not lead:
		warn(
			"no_lead",
			_("Farmer {0} has no free verified lead; the loan was saved without a lead.").format(farmer_id),
		)
	elif lead_changed and not update.get("lead_id"):
		warn(
			"lead_assigned_by_a2c",
			_("No lead_id was sent; the loan was put on lead {0}.").format(lead),
		)
	if res.get("application_id_mismatch"):
		warn(
			"lead_has_other_loan",
			_("Lead {0} also has another active loan application.").format(lead),
		)
	if lead and not res.get("lead_status_updated"):
		warn(
			"lead_status_not_updated",
			_("Lead {0} stays at {1}; it did not follow this loan's status.").format(
				lead, res.get("lead_status")
			),
		)
	purpose = update["loan_details"].get("purpose")
	if purpose is not None and sanitize_html(purpose) != purpose:
		warn("purpose_cleaned", _("Unsafe HTML was removed from the loan purpose."))
	if doc.flags.get("bank_overwritten_from"):
		warn(
			"bank_overwritten",
			_("The loan was recorded under bank {0}, the bank of its loan product.").format(doc.bank),
		)
	return found


def _write_webhook_audit(
	bank: str | None,
	update: dict,
	outcome: str,
	event_type: str,
	event_title: str,
	event_description: str,
	error_message: str | None = None,
	loan_snapshot: str | None = None,
	meta: dict | None = None,
) -> None:
	"""Append one A2C Loan Application Audit Event for a webhook item (including rejected ones).

	Best-effort for rejected/unchanged items so a logging failure never hides the webhook result.
	"""
	meta = meta or {}
	raw_id = _as_str(update.get("loan_application_id"))
	loan_application = meta.get("loan_application")
	if loan_application and not frappe.db.exists("A2C Loan Application", loan_application):
		# A newly inserted application may have been rolled back by the item's savepoint.
		loan_application = None
	desc = event_description
	if outcome in ("invalid", "unchanged"):
		if raw_id.strip():
			desc += "\n" + _("External ID: {0}").format(raw_id.strip())
		actor_label = user_display_email(frappe.session.user)
		if actor_label:
			desc += f"\nUpdated by: {actor_label}"
	lead = meta.get("lead")
	if lead and not frappe.db.exists("A2C Lead", lead):
		lead = None
	try:
		audit_event = frappe.new_doc("A2C Loan Application Audit Event")
		audit_event.update(
			{
				"loan_application": loan_application,
				"lead": lead,
				"bank": bank,
				"event_type": event_type,
				"event_title": event_title,
				"event_description": desc,
				"loan_snapshot": loan_snapshot,
				"outcome": outcome,
				"external_id": raw_id.strip(),
				"loan_application_id_raw": raw_id,
				"farmer_id": _as_str(update.get("farmer_id")) or None,
				"reported_lead_id": _as_str(update.get("lead_id")) or None,
				"reported_status": _as_str(update.get("status")) or None,
				"error_message": error_message,
				"warnings": frappe.as_json(meta["warnings"]) if meta.get("warnings") else None,
				"lead_id_mismatch": int(bool(meta.get("lead_id_mismatch"))),
				"application_id_mismatch": int(bool(meta.get("application_id_mismatch"))),
				"bank_overwritten": int(bool(meta.get("bank_overwritten"))),
				"request_payload": frappe.as_json(update),
			}
		)
		# Append-only audit trail; the service user may not hold create on it.
		audit_event.insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(title="Loan status webhook audit insert failed", defer_insert=True)


def _find_unbound_application(lead_id: str, bank: str) -> str | None:
	"""Find an A2C-created application on `lead_id` for `bank` with no `external_id` yet."""
	app = frappe.qb.DocType("A2C Loan Application")
	rows = (
		frappe.qb.from_(app)
		.select(app.name)
		.where(app.lead_id == lead_id)
		.where(app.bank == bank)
		.where((app.external_id.isnull()) | (app.external_id == ""))
		.where(app.docstatus != 2)
		.orderby(app.creation, order=frappe.qb.desc)
		.orderby(app.name, order=frappe.qb.desc)
		.limit(1)
		.for_update()
		.run(pluck=True)
	)
	return rows[0] if rows else None


def _resolve_stage(bank: str, state: str, stage_id: str | None, application=None) -> dict:
	"""The bank's stage for a report of `state`: the one `stage_id` names, else the one the
	application is already at within that state, else the state's first."""
	if stage_id is not None:
		stage = frappe.db.get_value(
			"A2C Loan Status Stage",
			{"bank": bank, "stage_id": stage_id, "archetype_state": state},
			["stage_id", "label"],
			as_dict=True,
		)
		if not stage:
			frappe.throw(
				_("Stage {0} is not one of your {1} stages").format(stage_id, state), frappe.ValidationError
			)
		return {"stage_id": stage.stage_id, "stage_label": stage.label}
	if application and application.status == state and application.stage_label:
		return {"stage_id": application.stage_id, "stage_label": application.stage_label}
	return resolve_bank_stage(bank, state)


def _lock_farmer_profiles(profiles: list[str]) -> None:
	"""Lock A2C Farmer Profile rows in sorted name order (same order as lead_workflow.py in #344).

	Always acquire farmer profile locks before any A2C Lead lock to prevent deadlocks.
	"""
	for profile_name in sorted(set(profiles)):
		frappe.db.get_value("A2C Farmer Profile", profile_name, "name", for_update=True)


def _resolve_farmer_and_lead(
	farmer_id: str,
	reported_lead: str | None,
	existing_doc,
	profiles: list[str],
	meta: dict,
) -> str | None:
	"""Single rule for resolving and validating the (external_id, lead_id, farmer_id) combination.
	`reported_lead` is already known to be verified.

	Lock order (matches lead_workflow.py in #344):
	  1. lock the farmer's A2C Farmer Profile rows sorted by name (serializes per farmer,
	     including the no-lead default-lead pick);
	  2. lock the A2C Lead row (explicit or chosen default) before the active-loan check.

	The first accepted call fixes the combination. Every later call whose combination
	differs in any part is refused as Invalid without moving the loan:
	  - same external_id with a different farmer_id or reported lead_id;
	  - same lead_id with a different farmer_id;
	  - same lead_id with a different external_id while that lead has an active loan
	    application (docstatus != 2 and status not in terminal_states()).

	Owner decisions:
	  - (a) comparison uses what the bank sent, not the lead A2C attached: if the first
	    call sent no lead_id (lead_assigned_by_a2c=1), later calls with no lead_id are
	    accepted and later calls sending any lead_id (even the attached lead) are refused;
	  - (b) A2C still attaches a free verified lead when the bank sends no lead_id
	    (lead_assigned_by_a2c).

	Error messages never include another farmer's or bank's data.
	"""
	# 1. Always lock farmer profile rows sorted by name before any lead lock or query.
	_lock_farmer_profiles(profiles)

	if existing_doc:
		stored_lead_from_bank = (
			None if existing_doc.get("lead_assigned_by_a2c") else (existing_doc.lead_id or None)
		)
		stored = (existing_doc.farmer_id or None, stored_lead_from_bank)
		incoming = (farmer_id or None, reported_lead or None)
		if stored != incoming:
			meta["lead_id_mismatch"] = True
			frappe.throw(
				_("Loan application {0} does not match the farmer and lead on record").format(
					existing_doc.external_id
				),
				frappe.ValidationError,
			)

	target_lead = reported_lead or (existing_doc.lead_id if existing_doc else None)

	if target_lead:
		# 2. Lock the lead row, then re-read and validate eligibility, ownership, and
		# active loans under the lock.
		ok, err, is_mismatch = _validate_lead_under_lock(
			target_lead,
			farmer_id,
			exclude_application=existing_doc.name if existing_doc else None,
		)
		if not ok:
			if is_mismatch:
				meta["lead_id_mismatch"] = True
			frappe.throw(err, frappe.ValidationError)
		return target_lead

	# A2C fills in a free verified lead when the bank sent none (under the farmer profile locks).
	return _pick_default_lead(profiles, farmer_id)


def _verified_lead_statuses() -> tuple[str, ...]:
	"""The statuses a lead only reaches once its farmer is verified."""
	return (*VERIFIED_STATUSES, *loan_statuses())


def _is_verified_lead(lead_id: str) -> bool:
	return frappe.db.get_value("A2C Lead", lead_id, "status") in _verified_lead_statuses()


def _validate_lead_under_lock(
	lead_id: str,
	farmer_id: str,
	*,
	require_open: bool = False,
	exclude_application: str | None = None,
) -> tuple[bool, str | None, bool]:
	"""Lock `lead_id` and validate eligibility under the lock.

	Shared by both the explicit lead_id path and the default-lead pick so lead status,
	farmer ownership, and active loans are always checked after acquiring the lock.
	Returns `(ok, error_message, is_mismatch)`.
	"""
	row = frappe.db.get_value(
		"A2C Lead", lead_id, ["status", "farmer_profile"], as_dict=True, for_update=True
	)
	if not row:
		return False, _("Lead {0} not found").format(lead_id), False

	if row.status not in _verified_lead_statuses():
		return False, _("Lead {0} is not verified").format(lead_id), False

	if require_open and row.status in terminal_lead_statuses():
		return False, _("Lead {0} is no longer open").format(lead_id), False

	lead_farmer = (
		frappe.db.get_value("A2C Farmer Profile", row.farmer_profile, "farmer_id")
		if row.farmer_profile
		else None
	)
	if lead_farmer != farmer_id:
		return False, _("Lead {0} belongs to another farmer").format(lead_id), True

	active_filters: dict = {"lead_id": lead_id, "docstatus": ("!=", 2)}
	if exclude_application:
		active_filters["name"] = ("!=", exclude_application)
	closed_states = terminal_states()
	if closed_states:
		active_filters["status"] = ("not in", closed_states)
	# bank-scope-exempt: validate under the lead lock that no other active loan exists
	if frappe.db.exists("A2C Loan Application", active_filters):
		return False, _("Lead {0} already has another active loan application").format(lead_id), True

	return True, None, False


def _pick_default_lead(profiles: list[str], farmer_id: str) -> str | None:
	"""Pick the farmer's newest verified, non-terminal lead without an active application, or None.

	Called while holding sorted FOR UPDATE locks on `profiles`. Validates each candidate
	under its lead lock so a lead rejected or taken while waiting is skipped.
	"""
	open_statuses = [s for s in _verified_lead_statuses() if s not in terminal_lead_statuses()]
	candidates = frappe.get_all(
		"A2C Lead",
		filters={"farmer_profile": ("in", profiles), "status": ("in", open_statuses)},
		order_by="creation desc, name desc",
		pluck="name",
	)
	for candidate in candidates:
		ok, _err, _is_mismatch = _validate_lead_under_lock(candidate, farmer_id, require_open=True)
		if ok:
			return candidate

	return None


def _lead_farmer_id(lead_id) -> str | None:
	profile = frappe.db.get_value("A2C Lead", lead_id, "farmer_profile")
	return frappe.db.get_value("A2C Farmer Profile", profile, "farmer_id") if profile else None


def _registry_farmer(farmer_id: str) -> dict:
	record = OpenG2PClient().find_farmer_by_farmer_id(farmer_id)
	if not record:
		frappe.throw(
			_("Farmer {0} not found in the farmer registry.").format(farmer_id), frappe.DoesNotExistError
		)
	return record


def _farmer_profiles(farmer_id: str, reported_lead: str | None) -> list[str]:
	"""The farmer's profiles, newest first. Unless the reported lead already carries this farmer
	id, the registry says whose Fayda ID it is, and the profiles holding that Fayda ID are given
	the farmer id. One with no account or consent is added if there is none."""
	known = _profiles_numbered(farmer_id)
	if known and reported_lead and _lead_farmer_id(reported_lead) == farmer_id:
		return known
	try:
		record = _registry_farmer(farmer_id)
	except Exception:
		# A farmer already on record does not wait on the registry.
		if not known:
			raise
		frappe.log_error(title="Loan status: farmer registry lookup failed", defer_insert=True)
		return known

	# Profiles known by the Fayda ID, and those that consented on the Farmer ID.
	# Lock and update in sorted profile-name order to prevent deadlocks.
	matches = sorted(
		dict.fromkeys(find_profiles_by_fayda_id(record["fayda_id"]) + find_profiles_by_fayda_id(farmer_id))
	)
	for profile in matches:
		current_farmer_id = frappe.db.get_value("A2C Farmer Profile", profile, "farmer_id", for_update=True)
		# An empty id, or the registry's internal record id; another FR- id is left alone.
		if not str(current_farmer_id or "").startswith("FR-"):
			# db.set_value: an agent's empty profile would fail its mandatory fields on save.
			frappe.db.set_value("A2C Farmer Profile", profile, "farmer_id", farmer_id, update_modified=False)
	profiles = _profiles_numbered(farmer_id)
	if profiles:
		return profiles

	# ignore_permissions: a bank records that the farmer exists; it is given no access by it.
	return [
		frappe.get_doc(
			{
				"doctype": "A2C Farmer Profile",
				"farmer_id": farmer_id,
				"fayda_id": record["fayda_id"],
				"first_name": record["first_name"],
				"last_name": record["last_name"],
			}
		)
		.insert(ignore_permissions=True, ignore_mandatory=True)
		.name
	]


def _profiles_numbered(farmer_id: str) -> list[str]:
	return frappe.get_all(
		"A2C Farmer Profile", filters={"farmer_id": farmer_id}, order_by="creation desc", pluck="name"
	)


def _farmer_fields(farmer_id: str, lead_id: str | None, profiles: list[str], application=None) -> dict:
	"""The application's farmer, lead and consent fields. `lead_id` is already known to be
	this farmer's; `profiles` are the farmer's, newest first, and never empty."""
	lead = (
		frappe.db.get_value(
			"A2C Lead",
			lead_id,
			["farmer_profile", "first_name", "last_name", "phone_number", "email"],
			as_dict=True,
		)
		if lead_id
		else frappe._dict()
	)
	profile_name = lead.farmer_profile or profiles[0]
	profile = frappe.db.get_value(
		"A2C Farmer Profile",
		profile_name,
		["first_name", "last_name", "phone_number", "email", "fayda_id"],
		as_dict=True,
	)
	first_name = profile.first_name or lead.first_name
	last_name = profile.last_name or lead.last_name
	if not first_name or not last_name:
		record = _registry_farmer(farmer_id)
		first_name = first_name or record["first_name"]
		last_name = last_name or record["last_name"]
	if not first_name or not last_name:
		frappe.throw(
			_("Farmer {0} has no name on record; complete their profile first.").format(farmer_id),
			frappe.ValidationError,
		)

	# Only an approved, unexpired consent raised for this lead whose data was fetched, and only
	# if no other application has it. Any other shares nothing.
	consent_id = lead_id and get_lead_unexpired_data_consent(lead_id)
	if consent_id and frappe.db.exists(  # one consent per application; bank-scope-exempt
		"A2C Loan Application", {"consent_id": consent_id, "name": ("!=", application or "")}
	):
		consent_id = None

	# The bank reads the application; without a consent it gets no more of the profile than
	# the farmer's name.
	shared = profile if consent_id else frappe._dict()

	return {
		"lead_id": lead_id or None,
		"farmer_profile": profile_name,
		"fayda_id": shared.fayda_id,
		"consent_id": consent_id,
		"first_name": first_name,
		"last_name": last_name,
		"phone_number": shared.phone_number or lead.phone_number,
		"email": shared.email or lead.email,
	}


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


def _loan_snapshot(doc, before: dict | None) -> dict:
	"""The loan fields as this update left them, as later ones overwrite the application.
	`previous` holds what each changed field was; a new application has nothing changed."""
	values = {field: doc.get(field) or None for field in LOAN_SNAPSHOT_FIELDS}
	previous = {
		field: before.get(field) or None
		for field in LOAN_SNAPSHOT_FIELDS
		if before and (before.get(field) or None) != values[field]
	}
	return {**values, "previous": previous}


def _result(doc, outcome: str) -> dict:
	result = {
		"outcome": outcome,
		# Kept for callers that read it: such a lead is now refused.
		"lead_id_mismatch": False,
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

		active_filters = {
			"lead_id": doc.lead_id,
			"name": ("!=", doc.name),
			"docstatus": ("!=", 2),
		}
		closed_states = terminal_states()
		if closed_states:
			active_filters["status"] = ("not in", closed_states)
		# bank-scope-exempt: checks whether the chosen lead holds another active application
		other_active_apps = frappe.get_all(
			"A2C Loan Application",
			filters=active_filters,
			fields=["name", "external_id", "bank"],
		)
		has_mismatch = bool(other_active_apps)
		result["application_id_mismatch"] = has_mismatch
		# Another bank's applications count towards the flag but are never named.
		bank = get_user_bank()
		own_ids = sorted({a["external_id"] or a["name"] for a in other_active_apps if a["bank"] == bank})
		if own_ids:
			result["conflicting_application_ids"] = own_ids
	return result
