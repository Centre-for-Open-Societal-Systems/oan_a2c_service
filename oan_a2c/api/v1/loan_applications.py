import json
from typing import Literal

import frappe
from frappe import _
from frappe.utils import cint, flt, sanitize_html
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	SafeDate,
	SafeEmail,
	api_doc,
	handle_api_errors,
	parse_multi_value,
	require_permission,
	success_response,
	to_tz_aware_iso,
	validate_request,
)
from pydantic import BaseModel, Field, model_validator

from oan_a2c.a2c_marketplace.administrative_area import location_names
from oan_a2c.a2c_marketplace.doctype_schemas import MAX_LOAN_AMOUNT, MAX_QUERY_AMOUNT
from oan_a2c.a2c_marketplace.farmer_identity import (
	hides_fayda_id,
	is_filled_profile,
	mask_fayda_id,
	redact_fayda_ids,
)
from oan_a2c.a2c_marketplace.lead_label import assigned_status_label
from oan_a2c.a2c_marketplace.lead_status import DUPLICATE, terminal_lead_statuses
from oan_a2c.a2c_marketplace.lead_workflow import (
	can_mark_duplicate_lead,
	can_reject_lead,
	find_possible_duplicate_lead,
	visible_lead_ids,
)
from oan_a2c.a2c_marketplace.loan_workflow import (
	draft_state,
	successful_states,
	terminal_states,
)
from oan_a2c.a2c_marketplace.permissions import (
	assert_can_work_lead,
	get_user_bank,
	get_user_farmer_profile,
	holds,
)
from oan_a2c.a2c_marketplace.stages import (
	build_status_payloads,
	get_stage_map,
	get_visible_stages,
	resolve_status_filter,
	status_payload,
)
from oan_a2c.api.auth import user_by_email, user_display_email
from oan_a2c.api.utils import (
	FieldValidationError,
	apply_status_transition,
	assert_product_bank_active,
	check_status_transition,
	file_download_response,
	resolve_workflow_transition,
)
from oan_a2c.api.v1.consent.bene360 import extract_identifier, extract_profile_fields
from oan_a2c.api.v1.consent.registry_view import build_registry_view
from oan_a2c.openagrinet_access_to_credit.doctype.a2c_consent_request.a2c_consent_request import (
	get_application_registry_data,
	get_lead_consent,
	get_lead_data_consent,
	get_lead_unexpired_data_consent,
	get_profile_data_consent,
	get_registry_data,
)

route = prefixed("/api")


class GetBasicProfileSchema(BaseModel):
	lead_id: str | None = Field(None, max_length=140)
	include_consent_data: int | None = None


class UpdateBasicProfileSchema(BaseModel):
	lead_id: str | None = Field(None, max_length=140)
	email: SafeEmail = None
	administrative_area: str | None = Field(None, max_length=140)


class LoanApplicationIDSchema(BaseModel):
	application_id: str = Field(..., min_length=1, max_length=140)


class LeadIDSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)


class GetAllLoansSchema(BaseModel):
	# Filters on the bank pipeline stage (label, stage_id, or external_code) or 'Active'.
	# Resolved per caller in get_all_loans via resolve_status_filter.
	status: str | None = Field(None, max_length=140)
	# MAX_QUERY_AMOUNT, not MAX_LOAN_AMOUNT: these are search bounds over existing
	# applications, and api/v1/leads.py accepts credit-information amounts far above
	# the catalogue cap. Capping the filter lower would hide those rows from search.
	loan_amount: float | None = Field(None, ge=0, le=MAX_QUERY_AMOUNT)
	min_loan_amount: float | None = Field(None, ge=0, le=MAX_QUERY_AMOUNT)
	max_loan_amount: float | None = Field(None, ge=0, le=MAX_QUERY_AMOUNT)
	loan_type: str | None = Field(None, max_length=140)
	# Location is the farmer profile's (the application has no location columns of its
	# own), one name per level. A `location` filter used to be accepted here and put a
	# nonexistent column into the WHERE clause, which failed the entire query.
	region: str | None = Field(None, max_length=140)
	woreda: str | None = Field(None, max_length=140)
	kebele: str | None = Field(None, max_length=140)
	phone_number: str | None = Field(None, max_length=50)
	farmer_id: str | None = Field(None, max_length=140)
	fayda_id: str | None = Field(None, max_length=140)
	loan_officer: str | None = Field(None, max_length=140)
	from_date: SafeDate = None
	to_date: SafeDate = None
	page: int | None = Field(None, ge=1)
	page_size: int | None = Field(None, ge=1, le=100)
	lead_id: str | None = Field(None, max_length=140)
	search_query: str | None = Field(None, max_length=140)
	sort_by: Literal["loan_amount", "creation"] | None = None
	sort_order: Literal["asc", "desc"] | None = None

	@model_validator(mode="after")
	def validate_loan_amount_range(self):
		if self.min_loan_amount is not None and self.max_loan_amount is not None:
			if self.min_loan_amount > self.max_loan_amount:
				raise ValueError("min_loan_amount cannot be greater than max_loan_amount.")
		return self


class BrowseProductsSchema(BaseModel):
	search: str | None = Field(None, max_length=140)
	bank: str | None = Field(None, max_length=140)
	loan_product: str | None = Field(None, max_length=140)
	min_amount: float | None = Field(None, ge=0, le=MAX_LOAN_AMOUNT)
	max_amount: float | None = Field(None, ge=0, le=MAX_LOAN_AMOUNT)
	limit: int = Field(20, ge=1, le=100)
	start: int = Field(0, ge=0)

	@model_validator(mode="after")
	def validate_amount_range(self):
		if self.min_amount is not None and self.max_amount is not None:
			if self.min_amount > self.max_amount:
				raise ValueError("min_amount cannot be greater than max_amount.")
		return self


class DownloadSupportingDocumentSchema(BaseModel):
	file_id: str = Field(..., min_length=1, max_length=140)
	view: int | None = None


class DeleteSupportingDocumentSchema(BaseModel):
	application_id: str = Field(..., min_length=1, max_length=140)
	file_id: str = Field(..., min_length=1, max_length=140)


class UpdateLoanStepSchema(BaseModel):
	application_id: str = Field(..., min_length=1, max_length=140)
	step: int = Field(..., ge=1, le=4)


class AssignLoanOfficerSchema(BaseModel):
	application_id: str = Field(..., min_length=1, max_length=140)
	loan_officer: str = Field(..., min_length=1, max_length=140)


def _require_draft(application_id):
	"""An application's documents change only while it is a draft (before submit), for anyone.

	After submission the bank reviews those files, so they must not change under it.
	"""
	if frappe.db.get_value("A2C Loan Application", application_id, "status") != draft_state():
		frappe.throw(
			_("Documents can only be changed while the application is a draft."), frappe.PermissionError
		)


def _list_supporting_documents(application_id: str) -> list[dict]:
	"""Files uploaded under a loan application, newest fields normalised for the API."""
	files = frappe.get_list(
		"File",
		filters={"attached_to_doctype": "A2C Loan Application", "attached_to_name": application_id},
		fields=["name", "file_name", "file_url", "creation"],
		ignore_permissions=False,
	)
	for f in files:
		f["creation"] = to_tz_aware_iso(f["creation"])
	return files


def _get_app(application_id, for_update=False):
	if not frappe.db.exists("A2C Loan Application", application_id):
		frappe.throw(_("Loan Application {0} not found").format(application_id), frappe.DoesNotExistError)
	return frappe.get_doc("A2C Loan Application", application_id, for_update=for_update)


def _resolve_loan_type(doc) -> str | None:
	"""Returns doc.loan_type with fallback to term_snapshot child table or product category."""
	loan_type = doc.get("loan_type")
	if loan_type:
		return loan_type

	for row in doc.get("term_snapshot") or []:
		if row.taxonomy == "Category" and row.term_name:
			return row.term_name

	if doc.get("loan_product"):
		category = frappe.db.get_value(
			"A2C Term Relationship",
			{"loan_product": doc.loan_product, "term_type": "Category"},
			"term_category",
		)
		if category:
			term = frappe.db.get_value("A2C Term Category", category, "term")
			t_name = frappe.db.get_value("A2C Term", term, "term_name") if term else None
			return t_name or category
	return None


def _attach_locations(records: list[dict]) -> None:
	"""Give each record the region, woreda and kebele of its farmer, one query for the page.

	A loan application keeps no location of its own: its place is its farmer's profile.
	"""
	profile_ids = list({r["farmer_profile"] for r in records if r.get("farmer_profile")})
	places = {}
	if profile_ids:
		places = {
			row.name: row
			for row in frappe.get_all(
				"A2C Farmer Profile",
				filters={"name": ["in", profile_ids]},
				fields=["name", "region", "woreda", "kebele"],
			)
		}
	for r in records:
		place = places.get(r.pop("farmer_profile", None)) or {}
		for level in ("region", "woreda", "kebele"):
			r[level] = place.get(level)


def _batch_resolve_loan_types(records: list[dict]) -> None:
	"""Batch resolve missing loan_type for records using term_snapshot or product category."""
	missing = [r for r in records if not r.get("loan_type")]
	if not missing:
		return

	app_ids = [r["application_id"] for r in missing if r.get("application_id")]
	snap_map = {}
	if app_ids:
		snapshots = frappe.get_all(
			"A2C Loan Application Term Snapshot",
			filters={"parent": ["in", app_ids], "taxonomy": "Category"},
			fields=["parent", "term_name"],
		)
		snap_map = {s.parent: s.term_name for s in snapshots if s.term_name}

	unresolved_prods = list(
		{
			r.get("loan_product")
			for r in missing
			if r.get("loan_product") and r.get("application_id") not in snap_map
		}
	)
	prod_type_map = {}
	if unresolved_prods:
		# bank-scope-exempt: reads taxonomy category terms for loan products
		cat_rows = frappe.get_all(
			"A2C Term Relationship",
			filters={"loan_product": ["in", unresolved_prods], "term_type": "Category"},
			fields=["loan_product", "term_category"],
		)
		if cat_rows:
			term_cats = {cr.term_category for cr in cat_rows if cr.term_category}
			term_cat_rows = frappe.get_all(
				"A2C Term Category",
				filters={"name": ["in", list(term_cats)]},
				fields=["name", "term"],
			)
			cat_to_term = {t.name: t.term for t in term_cat_rows if t.term}
			terms = list(set(cat_to_term.values()))
			term_rows = frappe.get_all(
				"A2C Term",
				filters={"name": ["in", terms]},
				fields=["name", "term_name"],
			)
			term_to_name = {tr.name: tr.term_name for tr in term_rows}

			for cr in cat_rows:
				term_id = cat_to_term.get(cr.term_category)
				name = term_to_name.get(term_id) or cr.term_category
				prod_type_map[cr.loan_product] = name

	for r in missing:
		r["loan_type"] = snap_map.get(r.get("application_id")) or prod_type_map.get(r.get("loan_product"))


PROFILE_REQUIRED_NAMES = {"first_name": "First name", "last_name": "Last name"}


def _require_profile_names(farmer_doc) -> None:
	"""Refuse to go on with a farmer profile that lacks a first or last name.

	Without this the profile's own mandatory check fires on save as a bare "Missing
	Fields" message. Raised per field, so the UI can show each one. A phone number is
	not checked: consent OTP needs the lead's, so a profile cannot get this far without.
	"""
	errors = {
		field: _("{0} is required for the farmer.").format(_(label))
		for field, label in PROFILE_REQUIRED_NAMES.items()
		if not farmer_doc.get(field)
	}
	if errors:
		raise FieldValidationError(errors=errors)


def _get_lead(lead_id):
	if not frappe.db.exists("A2C Lead", lead_id):
		frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
	return frappe.get_doc("A2C Lead", lead_id)


def _get_consent_details(consent_id: str) -> dict:
	"""Helper to retrieve and format consent request details and fields."""
	frappe.has_permission("A2C Consent Request", "read", doc=consent_id, throw=True)
	res_fields = (
		frappe.db.get_value(
			"A2C Consent Request",
			consent_id,
			["websub_delivered_at", "consent_type", "purpose", "validity_from", "validity_to"],
			as_dict=True,
		)
		or {}
	)
	# websub_delivered_at is a Datetime: emit a system-tz-aware ISO 8601 string
	# (…T…+HH:MM) to match every other timestamp this API returns, instead of a
	# bare, offset-less DB string.
	if res_fields.get("websub_delivered_at"):
		res_fields["websub_delivered_at"] = to_tz_aware_iso(res_fields["websub_delivered_at"])
	# validity_from/validity_to are Date fields (no time-of-day) — a plain
	# YYYY-MM-DD string is correct and carries no timezone.
	for key in ["validity_from", "validity_to"]:
		if res_fields.get(key):
			res_fields[key] = str(res_fields[key])

	requested_data_fields = frappe.get_all(
		"A2C Consent Data", filters={"parent": consent_id}, fields=["field_name", "field_value"]
	)
	res_fields["requested_data_fields"] = requested_data_fields
	return res_fields


def _farmer_data_for_caller(raw_data, *fayda_ids) -> tuple:
	"""(farmer_data, registry_view) as the caller may see them.

	A2C-610: a Development Agent's copy has the farmer's Fayda ID masked wherever the
	registry message carries it. `fayda_ids` are the IDs already known for the farmer;
	the record's own UIN is added to them.
	"""
	if raw_data and hides_fayda_id():
		raw_data = redact_fayda_ids(raw_data, [*fayda_ids, extract_identifier(raw_data, "UIN")])
	return raw_data or {}, build_registry_view(raw_data)


def _consented_profile_fields(raw_data) -> dict:
	"""The basic profile fields present in a consented registry record.

	A consent need not cover the farmer's personal details, so a record without them
	gives no fields.
	"""
	try:
		fields = extract_profile_fields(raw_data) if raw_data else {}
	except AttributeError, KeyError, TypeError, ValueError:
		return {}
	area = fields.get("administrative_area")
	names = location_names(area) if area else {}
	return {
		"first_name": fields.get("first_name"),
		"last_name": fields.get("last_name"),
		"phone_number": fields.get("phone_number"),
		"administrative_area": area,
		"region": names.get("region"),
		"zone": names.get("zone"),
		"woreda": names.get("woreda"),
		"kebele": names.get("kebele"),
	}


@route(
	"/v1/loan-applications/basic-profile",
	methods=("GET",),
	summary="Get the basic profile",
	tier="crm-internal",
)
@route(
	"/v1/loan-applications/<lead_id>/basic-profile",
	methods=("GET",),
	summary="Get the basic profile",
	tier="crm-internal",
)
@validate_request(GetBasicProfileSchema)
@handle_api_errors
@api_doc(summary="Get the basic profile", tags=["Loan Underwriting"])
def get_basic_profile(lead_id: str | None = None, include_consent_data: bool | None = None):
	"""
	Retrieves the basic profile information of a farmer associated with a lead (for staff)
	or for the currently authenticated farmer.

	A bank user gets only what the farmer consented to share on this lead, taken from
	that consent's registry record and never from the farmer profile. Without an
	approved, unexpired consent they get no farmer details.
	"""
	user = frappe.session.user
	bank_user = bool(lead_id and get_user_bank(user))
	if lead_id:
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		lead_doc = _get_lead(lead_id)

		profile_name = lead_doc.farmer_profile

		consent_id = get_lead_consent(lead_id)

		# A bank user is told there is no consented data, not that the lead has no profile.
		if not profile_name and not consent_id and not bank_user:
			frappe.throw(_("Farmer Profile not found for this lead"), frappe.ValidationError)
	else:
		profile_name = get_user_farmer_profile(user)
		if not profile_name:
			if holds(user, "A2C Lead", "read"):
				frappe.throw(_("lead_id is required"), frappe.ValidationError)
			return success_response(
				data={"farmer_profile_created": False, "consent_request": None},
				message="Basic profile retrieved successfully",
			)
		consent_id = None
		if profile_name:
			consent_id, first_name = frappe.db.get_value(
				"A2C Farmer Profile", profile_name, ["consent_id", "first_name"]
			)
			# A2C-563: the empty profile a first Fayda lookup creates is not the
			# farmer's data yet; the client polls farmer_profile_created for that.
			if not is_filled_profile(first_name):
				profile_name = None
		if not consent_id:
			consent_id = frappe.db.get_value(
				"A2C Consent Request",
				{"owner": user},
				"name",
				order_by="creation desc",
			)

	data = {"farmer_profile_created": bool(profile_name)}

	profile = None
	data_consent = None
	consented = {}
	if bank_user:
		data_consent = get_lead_unexpired_data_consent(lead_id)
		raw_data = get_registry_data(data_consent)
		consented = _consented_profile_fields(raw_data)
		data["farmer_profile_created"] = bool(raw_data)
		data["farmer_data_access"] = "consent" if raw_data else "none"
		data.update(consented)
		if raw_data:
			data["farmer_data"], data["registry_view"] = _farmer_data_for_caller(raw_data)
	elif profile_name:
		frappe.has_permission("A2C Farmer Profile", "read", doc=profile_name, throw=True)
		profile = frappe.get_doc("A2C Farmer Profile", profile_name)
		if not is_filled_profile(profile.first_name):
			data["farmer_profile_created"] = False
		data.update(
			{
				"first_name": profile.first_name,
				"last_name": profile.last_name,
				"phone_number": profile.phone_number,
				"email": profile.email,
				"administrative_area": profile.administrative_area,
				"region": profile.region,
				"woreda": profile.woreda,
				"kebele": profile.kebele,
				# The profile keeps no zone column; it is read off the area's path.
				"zone": location_names(profile.administrative_area)["zone"]
				if profile.administrative_area
				else None,
			}
		)

	if lead_id:
		place = profile.as_dict() if profile else consented
		data["status_label"] = assigned_status_label(lead_doc, place.get("woreda"), place.get("kebele"))
		data["is_terminal"] = lead_doc.status in terminal_lead_statuses()
		if lead_doc.status == DUPLICATE:
			persisted_dup = lead_doc.duplicate_of or None
			if persisted_dup and persisted_dup in visible_lead_ids([persisted_dup]):
				data["duplicate_of"] = persisted_dup
		elif not lead_doc.assigned_to and can_reject_lead(lead_doc):
			persisted_dup = lead_doc.duplicate_of or None
			if persisted_dup and persisted_dup in visible_lead_ids([persisted_dup]):
				data["duplicate_of"] = persisted_dup
			if not data["is_terminal"] and can_mark_duplicate_lead(lead_doc):
				other_with_loan = find_possible_duplicate_lead(
					lead_id, lead_doc.farmer_profile, consent_id, respect_permissions=True
				)
				if other_with_loan and (not persisted_dup or persisted_dup == other_with_loan):
					data["can_mark_duplicate"] = True
					if not persisted_dup:
						data["duplicate_of"] = other_with_loan
						data["warning"] = _(
							"Possible duplicate of {0}, which already has a loan application."
						).format(other_with_loan)

	consent_fayda_id = None
	if consent_id:
		consent_doc_data = (
			frappe.db.get_value(
				"A2C Consent Request",
				consent_id,
				["status", "otp_verified_at", "data_fetched_at", "farmer_fayda_id"],
				as_dict=True,
			)
			or {}
		)
		consent_fayda_id = consent_doc_data.get("farmer_fayda_id")
		data["consent_request"] = {
			"name": consent_id,
			"status": consent_doc_data.get("status"),
			"otp_verified": bool(consent_doc_data.get("otp_verified_at")),
			# Approved means granted; this says whether the farmer's data was also fetched.
			"data_fetched": bool(consent_doc_data.get("data_fetched_at")),
			# A bank user sees the Fayda ID only under a consent that is still valid.
			"farmer_fayda_id": consent_fayda_id if not bank_user or data_consent else None,
		}
		if include_consent_data:
			data.update(_get_consent_details(consent_id))
	else:
		data["consent_request"] = None

	if profile:
		# Staff see only what was consented to on this lead; a farmer sees their own.
		data_consent = get_lead_data_consent(lead_id) if lead_id else get_profile_data_consent(profile.name)
		raw_data = get_registry_data(data_consent or consent_id)
		profile_fayda_id = profile.fayda_id
		data["farmer_data"], data["registry_view"] = _farmer_data_for_caller(
			raw_data, profile_fayda_id, consent_fayda_id
		)

	# A2C-610: a Development Agent gets the Fayda ID masked, never the full value.
	if data["consent_request"] and hides_fayda_id():
		data["consent_request"]["farmer_fayda_id"] = mask_fayda_id(consent_fayda_id)

	return success_response(data=data, message="Basic profile retrieved successfully")


@route(
	"/v1/loan-applications/basic-profile",
	methods=("PATCH",),
	summary="Update the basic profile",
	tier="crm-internal",
)
@route(
	"/v1/loan-applications/<lead_id>/basic-profile",
	methods=("PATCH",),
	summary="Update the basic profile",
	tier="crm-internal",
)
@validate_request(UpdateBasicProfileSchema)
@handle_api_errors
@api_doc(summary="Update the basic profile", tags=["Loan Underwriting"])
def update_basic_profile(
	lead_id: str | None = None,
	email: str | None = None,
	administrative_area: str | None = None,
):
	"""
	Updates the email and location for a lead's farmer profile or the authenticated farmer.

	The location is one A2C Administrative Area (the kebele, or the deepest level known);
	the region, zone, woreda and kebele names follow from it.
	"""
	user = frappe.session.user
	lead_doc = None
	if lead_id:
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		assert_can_work_lead()
		lead_doc = _get_lead(lead_id)
		if not lead_doc.farmer_profile:
			frappe.throw(_("Farmer Profile not found for this lead"), frappe.ValidationError)
		profile_name = lead_doc.farmer_profile
	else:
		profile_name = get_user_farmer_profile(user)
		if not profile_name:
			frappe.throw(_("lead_id is required"), frappe.ValidationError)
		# The empty profile a first Fayda lookup creates (A2C-563) is not editable yet.
		if not profile_name or not is_filled_profile(
			frappe.db.get_value("A2C Farmer Profile", profile_name, "first_name")
		):
			frappe.throw(_("Farmer Profile not found"), frappe.ValidationError)

	frappe.has_permission("A2C Farmer Profile", "write", doc=profile_name, throw=True)
	farmer_doc = frappe.get_doc("A2C Farmer Profile", profile_name)
	_require_profile_names(farmer_doc)

	changed = False
	updates = {"email": email, "administrative_area": administrative_area}

	for field, value in updates.items():
		if value is not None:
			if farmer_doc.meta.has_field(field) and farmer_doc.get(field) != value:
				farmer_doc.set(field, value)
				changed = True
			if lead_doc and lead_doc.meta.has_field(field) and lead_doc.get(field) != value:
				lead_doc.set(field, value)
				changed = True

	if changed:
		farmer_doc.save(ignore_permissions=False)
		if lead_doc:
			# Agents read their leads but hold no write on them; the profile write above
			# carries the permission check.
			lead_doc.save(ignore_permissions=True)

	return success_response(
		data={
			"email": farmer_doc.email,
			"administrative_area": farmer_doc.administrative_area,
			"region": farmer_doc.region,
			"woreda": farmer_doc.woreda,
			"kebele": farmer_doc.kebele,
		},
		message="Basic profile updated successfully",
	)


def _can_move_to_archetype(doc, target_archetype: str, roles: list[str] | None = None) -> bool:
	"""Whether the caller may move `doc` to `target_archetype`, including same-archetype stage moves."""
	current_state = doc.get("workflow_state") or doc.status
	if target_archetype == current_state:
		from frappe.model.workflow import get_transitions

		# Same-archetype stage moves are allowed when the user holds `report` on the loan
		# application (bank-scoped via doc name) and the active workflow offers at least one
		# outgoing transition from the current state.
		return frappe.has_permission("A2C Loan Application", "report", doc=doc.name) and bool(
			get_transitions(doc)
		)
	if roles is None:
		roles = frappe.get_roles()
	return resolve_workflow_transition(doc, target_archetype, roles=roles)["allowed"]


def _allowed_stages_for_user(doc) -> list[dict]:
	"""Return the bank stages the current user may move `doc` to, per the active workflow."""
	if doc.docstatus != 0 or not frappe.has_permission("A2C Loan Application", "report"):
		return []

	roles = frappe.get_roles()
	allowed = []
	for stage_id, info in get_stage_map(doc.bank).items():
		if stage_id == doc.stage_id:
			continue
		target_archetype = info["archetype_state"]
		if _can_move_to_archetype(doc, target_archetype, roles=roles):
			allowed.append(
				{
					"stage_id": stage_id,
					"label": info["label"],
					"archetype_state": target_archetype,
					"sequence": info["sequence"],
				}
			)
	return allowed


@route(
	"/v1/loan-applications/<application_id>/full-profile",
	methods=("GET",),
	summary="Get the full underwriting profile",
	tier="bank-partner-standard",
)
@validate_request(LoanApplicationIDSchema)
@handle_api_errors
@api_doc(summary="Get the full underwriting profile", tags=["Loan Underwriting"])
def get_full_profile(**kwargs):
	"""
	Retrieves the full profile details of a loan application.
	"""
	application_id = kwargs.get("application_id")
	frappe.has_permission("A2C Loan Application", "read", doc=application_id, throw=True)
	doc = _get_app(application_id)
	status_info = status_payload(doc)

	fayda_id = doc.fayda_id
	hide_fayda_id = hides_fayda_id()

	loan_officer_name = None
	if doc.loan_officer:
		loan_officer_name = (
			frappe.db.get_value("User", doc.loan_officer, "full_name")
			or frappe.db.get_value("User", {"email": doc.loan_officer}, "full_name")
			or doc.loan_officer
		)

	data = {
		"application_id": doc.name,
		"external_id": doc.external_id,
		"lead_id": doc.lead_id,
		"first_name": doc.first_name,
		"last_name": doc.last_name,
		"phone_number": doc.phone_number,
		"farmer_id": doc.farmer_id,
		# A2C-610: masked for a Development Agent.
		"fayda_id": mask_fayda_id(fayda_id) if hide_fayda_id else fayda_id,
		"consent_id": doc.consent_id,
		"loan_type": _resolve_loan_type(doc),
		"loan_product": doc.loan_product,
		"loan_product_name": doc.loan_product_name,
		"loan_amount": flt(doc.loan_amount),
		"loan_reason": doc.loan_reason,
		"status": status_info["status"],
		"stage_id": status_info["stage_id"],
		"sequence": status_info["sequence"],
		"is_terminal": status_info["is_terminal"],
		"is_successful": status_info["is_successful"],
		"allowed_stages": _allowed_stages_for_user(doc),
		"loan_officer": user_display_email(doc.loan_officer) if doc.loan_officer else None,
		"loan_officer_name": loan_officer_name,
		"creation": to_tz_aware_iso(doc.creation),
		"submitted_at": to_tz_aware_iso(doc.submitted_at) if doc.submitted_at else None,
	}

	user = frappe.session.user
	if not get_user_bank(user):
		data["current_step"] = cint(doc.current_step)

	raw_data = get_application_registry_data(doc)
	consent_fayda_id = (
		frappe.db.get_value("A2C Consent Request", doc.consent_id, "farmer_fayda_id")
		if hide_fayda_id and doc.consent_id
		else None
	)
	data["farmer_data"], data["registry_view"] = _farmer_data_for_caller(raw_data, fayda_id, consent_fayda_id)
	data["supporting_documents"] = _list_supporting_documents(application_id)

	return success_response(data=data, message="Full profile retrieved successfully")


@route(
	"/v1/loan-applications/summary",
	methods=("GET",),
	summary="Get loan totals by pipeline status",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Get loan totals by pipeline status", tags=["Loan Underwriting"])
def get_loan_summary():
	frappe.has_permission("A2C Loan Application", "read", throw=True)

	user = frappe.session.user
	meta = frappe.get_meta("A2C Loan Application")
	has_loan_officer = meta.has_field("loan_officer")

	fields = ["status", "stage_label", {"COUNT": "*", "as": "count"}]
	group_by = "status, stage_label"
	if has_loan_officer:
		fields.insert(2, "loan_officer")
		group_by += ", loan_officer"

	counts = frappe.get_list(
		"A2C Loan Application", fields=fields, group_by=group_by, ignore_permissions=False
	)

	# Zero-fill from the caller's visible stages so an empty stage reads 0 rather than
	# going missing from the payload and rendering as a dash.
	visible_stages = get_visible_stages(user)
	summary = {"total": 0, "stages": dict.fromkeys([draft_state(), *(s["label"] for s in visible_stages)], 0)}

	my_applications = 0
	unassigned = 0

	for row in counts:
		count = row.get("count", 0)
		summary["total"] += count

		# The bank's stage, else the workflow state, as status_payload names it.
		stage_name = row.stage_label or row.status
		if stage_name:
			if stage_name not in summary["stages"]:
				summary["stages"][stage_name] = 0
			summary["stages"][stage_name] += count

		if has_loan_officer:
			if row.loan_officer == user:
				my_applications += count
			elif not row.loan_officer:
				unassigned += count

	summary["tab_counts"] = {"all": summary["total"]}
	if has_loan_officer:
		summary["tab_counts"]["my"] = my_applications
		summary["tab_counts"]["unassigned"] = unassigned

	return success_response(data=summary, message="Loan summary retrieved successfully")


@route(
	"/v1/loan-applications/metadata",
	methods=("GET",),
	summary="Get loan status dropdown options",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Get loan status dropdown options", tags=["Loan Underwriting"])
def get_loan_metadata():
	"""
	Retrieves status dropdown option lists for loan applications.
	"""
	frappe.has_permission("A2C Loan Application", "read", throw=True)

	user = frappe.session.user
	status_list = []
	if not get_user_bank(user):
		# The draft is the pre-submission state and has no stage behind it, so it is
		# prepended for bank-unbound callers and farmers; bank users only see post-submission stages.
		status_list.append(
			{
				"status": draft_state(),
				"stage_id": None,
				"sequence": None,
				"is_terminal": False,
				"is_successful": False,
			}
		)

	for stage in get_visible_stages(user):
		status_list.append(
			{
				"status": stage["label"],
				"stage_id": stage["stage_id"],
				"sequence": stage["sequence"],
				"is_terminal": stage["archetype_state"] in terminal_states(),
				"is_successful": stage["archetype_state"] in successful_states(),
			}
		)

	return success_response(data={"statuses": status_list}, message="Loan metadata retrieved successfully")


@route(
	"/v1/loan-applications", methods=("GET",), summary="List loan applications", tier="bank-partner-standard"
)
@validate_request(GetAllLoansSchema)
@handle_api_errors
@api_doc(summary="List loan applications", tags=["Loan Underwriting"])
def get_all_loans(**kwargs):
	"""
	Retrieves a paginated list of all loan applications matching given filter parameters.
	"""
	frappe.has_permission("A2C Loan Application", "read", throw=True)

	status = kwargs.get("status")
	loan_amount = kwargs.get("loan_amount")
	min_loan_amount = kwargs.get("min_loan_amount")
	max_loan_amount = kwargs.get("max_loan_amount")
	loan_type = kwargs.get("loan_type")
	region = kwargs.get("region")
	woreda = kwargs.get("woreda")
	kebele = kwargs.get("kebele")
	phone_number = kwargs.get("phone_number")
	farmer_id = kwargs.get("farmer_id")
	fayda_id = kwargs.get("fayda_id")
	from_date = kwargs.get("from_date")
	to_date = kwargs.get("to_date")
	loan_officer = kwargs.get("loan_officer")
	page = kwargs.get("page") or 1
	page_size = kwargs.get("page_size") or 20
	lead_id = kwargs.get("lead_id")
	search_query = kwargs.get("search_query")

	# Sorting: sort_by is Literal-constrained to safe columns, so it can't inject
	# into order_by. Defaults preserve the prior "newest first" behavior.
	#
	# `name asc` tiebreaks. This query is paginated and sort_by allows loan_amount,
	# where ties are common -- without a deterministic second key the order between
	# equal rows is undefined, so paging can repeat one application and skip another.
	sort_by = kwargs.get("sort_by") or "creation"
	sort_order = "asc" if kwargs.get("sort_order") == "asc" else "desc"
	order_by = f"{sort_by} {sort_order}, name asc"

	offset = (page - 1) * page_size

	filters = {}

	if status:
		filters.update(resolve_status_filter(status))

	if lead_id:
		filters["lead_id"] = lead_id

	if min_loan_amount is not None and max_loan_amount is not None:
		filters["loan_amount"] = ("between", [flt(min_loan_amount), flt(max_loan_amount)])
	elif min_loan_amount is not None:
		filters["loan_amount"] = (">=", flt(min_loan_amount))
	elif max_loan_amount is not None:
		filters["loan_amount"] = ("<=", flt(max_loan_amount))
	elif loan_amount is not None:
		filters["loan_amount"] = flt(loan_amount)

	if loan_type:
		# loan_type on A2C Loan Application is a free-text Data field (no Select options),
		# so accept the provided value(s) as-is. Single value or comma-separated multi-value.
		valid_loan_types = parse_multi_value(loan_type)
		if valid_loan_types:
			filters["loan_type"] = ["in", valid_loan_types]

	# One name per level of the hierarchy, each ANDed, matched on the farmer's profile.
	# A prefix match keeps this usable from a plain text box while still hitting an index.
	# Resolved to profile names first: Frappe's filters cannot join to a linked doctype.
	profile_filters = {
		location_field: ("like", f"{location_value}%")
		for location_field, location_value in (("region", region), ("woreda", woreda), ("kebele", kebele))
		if location_value
	}
	if profile_filters:
		matching_profiles = frappe.get_all("A2C Farmer Profile", filters=profile_filters, pluck="name")
		filters["farmer_profile"] = ["in", matching_profiles or ["__NONE__"]]

	if phone_number:
		filters["phone_number"] = ("like", f"{phone_number}%")

	if farmer_id:
		filters["farmer_id"] = ("like", f"{farmer_id}%")

	if fayda_id:
		filters["fayda_id"] = ("like", f"{fayda_id}%")

	# Assignment tab filter: exactly three options, matching get_loan_summary's
	# tab_counts -- "all" (no filter), "my" (loans where the caller is the officer),
	# "unassigned" (no officer). Any other value is ignored (treated as "all").
	if loan_officer:
		tab = str(loan_officer).strip().lower()
		if tab == "my":
			filters["loan_officer"] = frappe.session.user
		elif tab == "unassigned":
			filters["loan_officer"] = ["in", ["", None]]

	if from_date and to_date:
		filters["creation"] = ("between", [from_date, f"{to_date} 23:59:59"])
	elif from_date:
		filters["creation"] = (">=", from_date)
	elif to_date:
		filters["creation"] = ("<=", f"{to_date} 23:59:59")

	or_filters = []
	if search_query:
		search_query_param = f"%{search_query}%"
		or_filters.append(["name", "like", search_query_param])
		or_filters.append(["external_id", "like", search_query_param])
		or_filters.append(["phone_number", "like", search_query_param])
		or_filters.append(["farmer_id", "like", search_query_param])
		or_filters.append(["fayda_id", "like", search_query_param])
		or_filters.append(["first_name", "like", search_query_param])
		or_filters.append(["last_name", "like", search_query_param])
		or_filters.append(["loan_product_name", "like", search_query_param])
		or_filters.append(["loan_product", "like", search_query_param])

	# Count via get_list (not frappe.db.count) so the bank User Permission is
	# applied identically to the records query below — otherwise the total can
	# report cross-bank rows that aren't in the returned page.
	count_res = frappe.get_list(
		"A2C Loan Application",
		filters=filters,
		or_filters=or_filters or None,
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
		ignore_permissions=False,
	)
	total_records = count_res[0].get("count") if count_res else 0

	user = frappe.session.user
	can_see_step = not get_user_bank(user)

	fields = [
		"name as application_id",
		"external_id",
		"status",
		"stage_id",
		"stage_label",
		"lead_id",
		"first_name",
		"last_name",
		"loan_amount",
		"loan_type",
		"loan_product",
		"loan_product_name",
		"bank",
		"farmer_profile",
		"phone_number",
		"farmer_id",
		"fayda_id",
		"creation",
		"submitted_at",
	]
	if can_see_step:
		fields.append("current_step as step")

	records = frappe.get_list(
		"A2C Loan Application",
		filters=filters,
		or_filters=or_filters or None,
		fields=fields,
		order_by=order_by,
		limit_start=offset,
		page_length=page_size,
		ignore_permissions=False,
	)

	build_status_payloads(records)
	_batch_resolve_loan_types(records)
	_attach_locations(records)
	hide_fayda_id = hides_fayda_id(user)
	for r in records:
		# A2C-610: a Development Agent gets the ID masked.
		if hide_fayda_id:
			r["fayda_id"] = mask_fayda_id(r["fayda_id"])
		r["loan_amount"] = float(r["loan_amount"]) if r.get("loan_amount") else 0.0
		if can_see_step:
			r["step"] = cint(r.get("step"))
		r["creation"] = to_tz_aware_iso(r["creation"])
		r["submitted_at"] = to_tz_aware_iso(r["submitted_at"]) if r.get("submitted_at") else None

	total_pages = -(-total_records // page_size)
	has_next = offset + page_size < total_records

	pagination = {
		"page": page,
		"limit": page_size,
		"total": total_records,
		"total_pages": total_pages,
		"has_next": has_next,
	}

	return success_response(
		data=records, message="Loan applications retrieved successfully", pagination=pagination
	)


@route(
	"/v1/loan-applications/<application_id>/documents",
	methods=("POST",),
	summary="Upload a supporting document",
	tier="uploads",
)
@validate_request(LoanApplicationIDSchema)
@handle_api_errors
@api_doc(summary="Upload a supporting document", tags=["Loan Underwriting"])
def upload_supporting_documents(**kwargs):
	"""
	Uploads private supporting document files for a specific loan application.
	"""
	application_id = kwargs.get("application_id")

	frappe.has_permission("A2C Loan Application", "write", doc=application_id, throw=True)
	_require_draft(application_id)
	doc = _get_app(application_id)

	if not frappe.request.files:
		frappe.throw(_("No files found in request"), frappe.ValidationError)

	MAX_FILE_COUNT = 5
	if len(frappe.request.files) > MAX_FILE_COUNT:
		frappe.throw(
			_("Maximum {0} files can be uploaded at a time.").format(MAX_FILE_COUNT), frappe.ValidationError
		)

	uploaded_files = []
	ALLOWED_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg")
	MAX_FILE_SIZE = 5 * 1024 * 1024

	for _key, file_storage in frappe.request.files.items():
		filename = file_storage.filename.lower()
		if not filename.endswith(ALLOWED_EXTENSIONS):
			frappe.throw(
				_("Invalid file type for {0}. Only PDF, PNG, and JPG are allowed.").format(filename),
				frappe.ValidationError,
			)

		file_storage.seek(0, 2)
		file_size = file_storage.tell()
		file_storage.seek(0)
		if file_size > MAX_FILE_SIZE:
			frappe.throw(_("File {0} exceeds the 5MB size limit.").format(filename), frappe.ValidationError)

		content = file_storage.read()

		# Content sniffing (magic bytes validation) to prevent extension spoofing
		content_prefix = content[:8]
		is_pdf = content_prefix.startswith(b"%PDF")
		is_png = content_prefix.startswith(b"\x89PNG\r\n\x1a\n")
		is_jpeg = content_prefix.startswith(b"\xff\xd8\xff")

		if filename.endswith(".pdf") and not is_pdf:
			frappe.throw(
				_("File {0} is not a valid PDF file.").format(file_storage.filename), frappe.ValidationError
			)
		elif filename.endswith((".jpg", ".jpeg")) and not is_jpeg:
			frappe.throw(
				_("File {0} is not a valid JPEG/JPG image.").format(file_storage.filename),
				frappe.ValidationError,
			)
		elif filename.endswith(".png") and not is_png:
			frappe.throw(
				_("File {0} is not a valid PNG image.").format(file_storage.filename), frappe.ValidationError
			)
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": file_storage.filename,
				"content": content,
				"attached_to_doctype": "A2C Loan Application",
				"attached_to_name": doc.name,
				"is_private": 1,
			}
		)
		file_doc.insert(ignore_permissions=False)
		uploaded_files.append(
			{"name": file_doc.name, "file_url": file_doc.file_url, "file_name": file_doc.file_name}
		)

	if uploaded_files:
		filenames = ", ".join(f["file_name"] for f in uploaded_files)
		actor_label = user_display_email(frappe.session.user) or "System"
		description = _("Uploaded {0} document(s): {1}\nUpdated by: {2}").format(
			len(uploaded_files), filenames, actor_label
		)
		audit_event = frappe.new_doc("A2C Loan Application Audit Event")
		audit_event.loan_application = application_id
		audit_event.bank = doc.bank
		audit_event.event_type = "Document Uploaded"
		audit_event.event_title = "Document Uploaded"
		# ignore_permissions=True: A2C Lead Audit Event is an append-only trail that
		# must record the upload regardless of whether the uploader holds DocPerm on
		# it -- a farmer uploading their own document does not. The write is a fixed,
		# server-composed record about an action already authorised above, so there
		# is no user-controlled permission decision being skipped here.
		audit_event.event_description = description
		audit_event.insert(ignore_permissions=True)

	return success_response(
		data={"uploaded_files": uploaded_files}, message="Supporting documents uploaded successfully"
	)


@route(
	"/v1/loan-applications/<application_id>/documents",
	methods=("GET",),
	summary="List supporting documents",
	tier="crm-internal",
)
@validate_request(LoanApplicationIDSchema)
@handle_api_errors
@api_doc(summary="List supporting documents", tags=["Loan Underwriting"])
def get_supporting_documents(**kwargs):
	"""
	Retrieves list information for all files uploaded under a loan application.
	"""
	application_id = kwargs.get("application_id")

	frappe.has_permission("A2C Loan Application", "read", doc=application_id, throw=True)
	_get_app(application_id)

	files = _list_supporting_documents(application_id)

	return success_response(data=files, message="Supporting documents retrieved successfully")


@route(
	"/v1/loan-applications/<application_id>/documents/<file_id>/content",
	methods=("GET",),
	summary="Download a supporting document",
	tier="crm-internal",
)
@validate_request(DownloadSupportingDocumentSchema)
@handle_api_errors
@api_doc(summary="Download a supporting document", tags=["Loan Underwriting"])
def download_supporting_document(**kwargs):
	"""
	Downloads or streams the content of an uploaded private supporting document.
	"""
	file_id = kwargs.get("file_id")
	view = kwargs.get("view")

	file_doc = None
	if frappe.db.exists("File", file_id):
		file_doc = frappe.get_doc("File", file_id)

	if file_doc:
		if file_doc.attached_to_doctype and file_doc.attached_to_name:
			frappe.has_permission(
				file_doc.attached_to_doctype, "read", doc=file_doc.attached_to_name, throw=True
			)
		else:
			frappe.has_permission("File", "read", doc=file_doc, throw=True)
	else:
		frappe.has_permission("File", "read", throw=True)
		frappe.throw(_("File not found"), frappe.DoesNotExistError)

	return file_download_response(file_doc, inline=bool(view))


@route(
	"/v1/loan-applications/<application_id>/documents/<file_id>",
	methods=("DELETE",),
	summary="Delete a supporting document",
	tier="crm-internal",
)
@validate_request(DeleteSupportingDocumentSchema)
@handle_api_errors
@api_doc(summary="Delete a supporting document", tags=["Loan Underwriting"])
def delete_supporting_document(**kwargs):
	"""
	Deletes an attached supporting document from a loan application.
	"""
	application_id = kwargs.get("application_id")
	file_id = kwargs.get("file_id")

	frappe.has_permission("A2C Loan Application", "write", doc=application_id, throw=True)
	_require_draft(application_id)
	_get_app(application_id)

	if not frappe.db.exists(
		"File",
		{"name": file_id, "attached_to_doctype": "A2C Loan Application", "attached_to_name": application_id},
	):
		frappe.throw(_("File not found or not attached to this application"), frappe.DoesNotExistError)

	file_name = frappe.db.get_value("File", file_id, "file_name")
	frappe.delete_doc("File", file_id, ignore_permissions=False)

	actor_label = user_display_email(frappe.session.user) or "System"
	description = "{0}\n{1}".format(
		_("Deleted document: {0}").format(file_name), _("Updated by: {0}").format(actor_label)
	)
	audit_event = frappe.new_doc("A2C Loan Application Audit Event")
	audit_event.loan_application = application_id
	audit_event.bank = frappe.db.get_value("A2C Loan Application", application_id, "bank")
	audit_event.event_type = "Document Deleted"
	audit_event.event_title = "Document Deleted"
	# ignore_permissions=True: see the note in upload_supporting_documents -- the
	# audit trail records the deletion even when the caller has no DocPerm on it.
	audit_event.event_description = description
	audit_event.insert(ignore_permissions=True)

	return success_response(message=_("Document deleted successfully."))


@route(
	"/v1/loan-applications",
	methods=("POST",),
	summary="Convert a lead into a loan application",
	tier="crm-internal",
)
@validate_request(LeadIDSchema)
@handle_api_errors
@api_doc(summary="Convert a lead into a loan application", tags=["Loan Underwriting"])
def create_loan_application(**kwargs):
	"""
	Creates an A2C Loan Application by copying data from the Lead's linked Farmer Profile and Credit Information.

	The application is linked to the consent request raised for this lead. A lead with none
	is refused; the caller cannot name another.
	"""
	lead_id = kwargs.get("lead_id")
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
	assert_can_work_lead()
	frappe.has_permission("A2C Loan Application", "create", throw=True)
	lead_doc = _get_lead(lead_id)

	# Acquire a database-level transaction row/gap lock (get_value with for_update) to prevent TOCTOU
	# race conditions during concurrent API requests.
	# Alternative unique constraints cannot be enforced on the database layer because some values
	# (such as lead_id) are not guaranteed to be unique under database schemas without custom migration scripts.
	# Lock-only query (returns nothing to the caller); the permission-checked read
	# is the frappe.get_list below. Locking across banks is safe. bank-scope-exempt
	frappe.db.get_value("A2C Loan Application", {"lead_id": lead_id}, "name", for_update=True)
	existing = frappe.get_list(
		"A2C Loan Application",
		filters={"lead_id": lead_id},
		fields=["name"],
		limit=1,
		ignore_permissions=False,
	)
	if existing:
		frappe.throw(_("Loan application already exists for this lead"), frappe.ValidationError)

	farmer_profile_name = lead_doc.get("farmer_profile")
	if not farmer_profile_name:
		frappe.throw(
			_("No Farmer Profile found for this lead. Webhook consent might not be completed."),
			frappe.ValidationError,
		)

	frappe.has_permission("A2C Farmer Profile", "read", doc=farmer_profile_name, throw=True)
	farmer_profile = frappe.get_doc("A2C Farmer Profile", farmer_profile_name)
	_require_profile_names(farmer_profile)

	credit_infos = frappe.get_list(
		"A2C Credit Information",
		filters={"lead": lead_id},
		fields=["loan_type", "loan_amount", "purpose_message", "loan_product"],
		order_by="creation desc",
		limit=1,
		ignore_permissions=False,
	)

	if not credit_infos:
		frappe.throw(
			_(
				"Credit Information is missing for this lead. A loan application requires a valid loan amount."
			),
			frappe.ValidationError,
		)

	credit_info = credit_infos[0]

	# bank is mandatory on the loan application and is derived from the chosen
	# product. Without a product we cannot attribute the application to a bank.
	loan_product = credit_info.get("loan_product")
	if not loan_product:
		frappe.throw(
			_("Credit Information for this lead has no loan product, so the bank cannot be determined."),
			frappe.ValidationError,
		)

	# bank-scope-exempt — reading the product's own bank to stamp the application;
	# not a cross-bank query.
	bank = frappe.db.get_value("A2C Loan Product", loan_product, "bank")
	if not bank:
		frappe.throw(
			_("Loan Product {0} is not linked to a bank.").format(loan_product), frappe.ValidationError
		)
	# The credit information may predate the bank's suspension; an application
	# must not be raised against a bank that cannot trade.
	assert_product_bank_active(loan_product, bank=bank)

	loan_app = frappe.new_doc("A2C Loan Application")
	loan_app.lead_id = lead_id
	loan_app.farmer_profile = farmer_profile.name

	# Dynamically copy all matching fields from Farmer Profile to Loan Application
	fields_to_ignore = {"name", "owner", "creation", "modified", "modified_by", "idx", "docstatus"}
	for field in farmer_profile.meta.fields:
		if field.fieldname not in fields_to_ignore and loan_app.meta.has_field(field.fieldname):
			loan_app.set(field.fieldname, farmer_profile.get(field.fieldname))

	# The registry may hold no phone for the farmer; the agent captured one on the lead.
	if not loan_app.phone_number:
		loan_app.phone_number = lead_doc.get("phone_number")

	consent_id = get_lead_data_consent(lead_id) or get_lead_consent(lead_id)
	if not consent_id:
		frappe.throw(_("A consent request is required to create a loan application."), frappe.MandatoryError)
	frappe.has_permission("A2C Consent Request", "read", doc=consent_id, throw=True)
	loan_app.consent_id = consent_id

	if not loan_app.fayda_id and loan_app.consent_id:
		loan_app.fayda_id = frappe.db.get_value("A2C Consent Request", loan_app.consent_id, "farmer_fayda_id")

	loan_app.loan_type = credit_info.loan_type
	loan_app.loan_amount = flt(credit_info.loan_amount)
	loan_app.requested_amount = flt(credit_info.loan_amount)
	loan_app.loan_reason = credit_info.purpose_message
	loan_app.loan_product = loan_product
	loan_app.loan_product_name = frappe.db.get_value("A2C Loan Product", loan_product, "product_name")
	loan_app.bank = bank
	loan_app.status = draft_state()

	loan_app.insert(ignore_permissions=False)

	# NOTE: the lead is intentionally NOT advanced here. It follows the loan application
	# (sync_lead_with_loan) once the application is submitted: "Loan <state>" for each
	# state the bank moves it to.

	status_info = status_payload(loan_app)
	return success_response(
		data={
			"application_id": loan_app.name,
			"lead_status": lead_doc.status,
			"application": {
				"name": loan_app.name,
				"status": status_info["status"],
				"stage_id": status_info["stage_id"],
				"sequence": status_info["sequence"],
				"is_terminal": status_info["is_terminal"],
				"is_successful": status_info["is_successful"],
				"first_name": loan_app.first_name,
				"last_name": loan_app.last_name,
				"loan_type": loan_app.loan_type,
				"loan_amount": loan_app.loan_amount,
				"current_step": loan_app.current_step,
			},
		},
		message="Loan application created successfully",
	)


class UpdateLoanStatusSchema(BaseModel):
	application_id: str = Field(..., min_length=1, max_length=140)
	status: str = Field(..., min_length=1, max_length=140)
	reason: str | None = Field(None, max_length=2000)

	# Removed strict status validation because status can now be a stage_id or label.
	# Validation will happen in the endpoint using resolve_bank_stage.


@route(
	"/v1/loan-applications/<application_id>/status",
	methods=("PATCH",),
	summary="Move an application to a new pipeline stage",
	tier="bank-partner-standard",
)
@validate_request(UpdateLoanStatusSchema)
@handle_api_errors
@api_doc(summary="Move an application to a new pipeline stage", tags=["Loan Underwriting"])
@require_permission("A2C Loan Application", "report")
def update_loan_status(**kwargs):
	"""
	Updates the status of a loan application. Cannot update if current status is terminal.
	Accepts a loan workflow state ('Disbursed') or a bank-defined stage ID/label.
	Allowed transitions are governed by the active A2C Loan Application Workflow.
	"""
	application_id = kwargs.get("application_id")
	status_input = kwargs.get("status")
	reason = kwargs.get("reason")

	if reason:
		reason = sanitize_html(reason)

	# Read (not write) is the gate here: Bank Agent is a read-only role on loan
	# applications but is authorised to change *status* only. Authorisation for the
	# transition itself is enforced by the workflow's per-role `allowed` gate below,
	# and read is bank-scoped (bank_scope_doc), so an agent can only act on his own
	# bank's loans. ignore_permissions lets the workflow save/submit despite the
	# role lacking write.
	frappe.has_permission("A2C Loan Application", "read", doc=application_id, throw=True)
	# Locked until the request ends, so two concurrent changes (say a Reject and a forward
	# move) cannot both pass the checks below against the same starting stage.
	doc = _get_app(application_id, for_update=True)
	doc.flags.ignore_permissions = True

	from oan_a2c.a2c_marketplace.stages import resolve_bank_stage

	resolved = resolve_bank_stage(doc.bank, status_input)

	target_archetype = resolved["archetype_state"]
	stage_changed = doc.stage_id != resolved["stage_id"] or doc.stage_label != resolved["stage_label"]
	status_changed = (doc.get("workflow_state") or doc.get("status")) != target_archetype

	if not stage_changed and not status_changed:
		frappe.throw(
			_("The application is already at '{0}'.").format(resolved["stage_label"]), frappe.ValidationError
		)

	# Refuse an illegal or unauthorised workflow move before anything is written. The stage
	# save below fires on_update, which moves the dashboard counters in the cache, and a
	# rollback cannot move them back.
	# check_status_transition returns early when the archetype does not change, so enforce
	# the same workflow/DocPerm rule used by _allowed_stages_for_user here as well.
	# Submitted/cancelled applications (docstatus != 0) have no workflow transitions; let them
	# fall through to doc.save() so they keep returning VALIDATION_ERROR (update after submit).
	if not status_changed and doc.docstatus == 0 and not _can_move_to_archetype(doc, target_archetype):
		frappe.throw(
			_("You are not allowed to change status from '{0}' to '{1}'.").format(
				doc.stage_label or doc.status, resolved["stage_label"]
			),
			frappe.PermissionError,
		)
	check_status_transition(doc, target_archetype)

	# The stage is saved BEFORE the transition, through a real save:
	# - Completed or Rejected applications are submitted, so Frappe refuses stage changes;
	# - on_update -> stats_cache.on_application_change buckets the dashboard's
	#   `stage_counts` on `stage_label`, so the counter follows the move, including one
	#   between two stages of the same archetype, where apply_status_transition does nothing;
	# - apply_workflow reloads the document from the db, so the stage has to be there first.
	#
	# handle_api_errors (oan_a2c.api.utils, not the oan_auth_service one) returns the 400
	# envelope without rolling back, and Frappe commits a PATCH that returns normally. A
	# failure inside the workflow after the stage save would otherwise leave the new stage
	# committed, so the savepoint takes both writes back together.
	frappe.db.savepoint("update_loan_status")
	# The saves below would ring the bell from on_update, without the reason; it is rung
	# once at the end instead.
	doc.flags.status_notification_by_caller = True
	try:
		if stage_changed:
			doc.stage_id = resolved["stage_id"]
			doc.stage_label = resolved["stage_label"]
			doc.save()

		# The workflow submits the doc (docstatus 1) on Complete/Reject.
		apply_status_transition(doc, target_archetype)
	except Exception:
		frappe.db.rollback(save_point="update_loan_status")
		raise
	finally:
		doc.flags.status_notification_by_caller = False

	# Insert Loan Application Audit Event
	description = _("Changed to {0} ({1})").format(resolved["stage_label"], target_archetype)
	if reason:
		description += f"\nReason: {reason}"
	actor_label = user_display_email(frappe.session.user)
	if actor_label:
		description += f"\nUpdated by: {actor_label}"

	audit_event = frappe.new_doc("A2C Loan Application Audit Event")
	audit_event.loan_application = application_id
	audit_event.bank = doc.bank
	audit_event.event_type = "Status Changed"
	audit_event.event_title = "Status Updated"
	audit_event.event_description = description
	# ignore_permissions=True: append-only audit trail, same as upload/delete_supporting_document.
	# Bank Admin/Agent have create=0 on the audit doctype, so a plain insert() throws
	# PermissionError after the status already changed -- breaking the endpoint for the
	# very roles it targets and leaving no audit record.
	audit_event.insert(ignore_permissions=True)

	# Farmer SMS (queued in this transaction, sent only after it commits).
	from oan_a2c.oan_messaging.notify import notify_status_change

	notify_status_change(doc, target_archetype, resolved["stage_label"], status_changed=status_changed)
	# The bank team's and the Development Agent's bell, held back during the saves above.
	doc.notify_status_changed(reason=reason)

	return success_response(message=_("Loan status updated to {0}.").format(resolved["stage_label"]))


@route(
	"/v1/loan-applications/<application_id>/step",
	methods=("PATCH",),
	summary="Advance an application's processing step",
	tier="crm-internal",
)
@validate_request(UpdateLoanStepSchema)
@handle_api_errors
@api_doc(summary="Advance an application's processing step", tags=["Loan Underwriting"])
def update_loan_step(**kwargs):
	"""
	Updates the current step of a loan application.
	"""
	application_id = kwargs.get("application_id")
	step = kwargs.get("step")

	frappe.has_permission("A2C Loan Application", "write", doc=application_id, throw=True)
	doc = _get_app(application_id)

	doc.current_step = step
	doc.save(ignore_permissions=False)
	return success_response(
		data={"application_id": doc.name, "current_step": doc.current_step},
		message=f"Loan application step updated to {doc.current_step}",
	)


@route(
	"/v1/loan-applications/<application_id>/officer",
	methods=("PATCH",),
	summary="Assign a loan officer",
	tier="crm-internal",
)
@validate_request(AssignLoanOfficerSchema)
@handle_api_errors
@api_doc(summary="Assign a loan officer", tags=["Loan Underwriting"])
def assign_loan_officer(**kwargs):
	"""
	Assigns a loan officer to a loan application.
	"""
	application_id = kwargs.get("application_id")
	loan_officer = kwargs.get("loan_officer")

	frappe.has_permission("A2C Loan Application", "write", doc=application_id, throw=True)

	officer_user = user_by_email(loan_officer) or loan_officer
	if not frappe.db.exists("User", {"name": officer_user, "enabled": 1}):
		frappe.throw(
			_("User '{0}' is not a valid active user").format(loan_officer), frappe.DoesNotExistError
		)

	doc = _get_app(application_id)
	doc.loan_officer = officer_user
	doc.save(ignore_permissions=False)

	officer_name = frappe.db.get_value("User", officer_user, "full_name") or loan_officer

	return success_response(
		data={
			"application_id": doc.name,
			"loan_officer": user_display_email(officer_user) or officer_user,
			"loan_officer_name": officer_name,
		},
		message="Loan officer assigned successfully.",
	)
