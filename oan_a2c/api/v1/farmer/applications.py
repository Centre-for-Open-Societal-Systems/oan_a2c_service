import json

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime
from oan_auth_service.api.idempotency import idempotent
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	api_doc,
	handle_api_errors,
	require_permission,
	success_response,
	to_tz_aware_iso,
	validate_request,
)
from pydantic import BaseModel, Field

from oan_a2c.a2c_marketplace.farmer_identity import (
	FILLED_PROFILE_FILTER,
	assert_own_fayda_id,
	bind_fayda_id,
	get_own_fayda_id,
)
from oan_a2c.a2c_marketplace.loan_workflow import draft_state, entry_state
from oan_a2c.a2c_marketplace.stages import (
	build_status_payloads,
	resolve_status_filter,
	status_payload,
)
from oan_a2c.api.utils import apply_status_transition, assert_product_selectable
from oan_a2c.api.v1.consent.registry_view import build_registry_view
from oan_a2c.api.v1.loan_applications import (
	GetAllLoansSchema,
	LoanApplicationIDSchema,
	_batch_resolve_loan_types,
	_get_app,
	_resolve_loan_type,
)
from oan_a2c.openagrinet_access_to_credit.doctype.a2c_consent_request.a2c_consent_request import (
	get_application_registry_data,
	has_farmer_data,
)

route = prefixed("/api")


class CreateFarmerApplicationSchema(BaseModel):
	loan_product: str = Field(..., min_length=1, max_length=140)
	# Optional so a farmer can save a draft before deciding the amount; submit requires it.
	requested_amount: float | None = Field(None, ge=1)
	loan_reason: str | None = Field(None, max_length=2000)
	consent_request: str | None = Field(None, max_length=140)


class UpdateFarmerApplicationSchema(BaseModel):
	application_id: str = Field(..., min_length=1, max_length=140)
	requested_amount: float | None = Field(None, ge=1)
	loan_reason: str | None = Field(None, max_length=2000)
	consent_request: str | None = Field(None, max_length=140)


class DraftAlreadyExists(frappe.ValidationError):
	"""The farmer already has a draft for this product; `details.application_id` names it."""

	http_status_code = 409

	def __init__(self, message, application_id):
		super().__init__(message)
		self.details = {"application_id": application_id}


def _amount_or_none(value):
	"""An amount the farmer has not entered yet is stored as 0 and reported as None."""
	return flt(value) or None


def _profile_snapshot(profile, user):
	"""The farmer's details an application keeps its own copy of, taken from their profile.

	The bank reads the application's copy before the profile's, so the copy has to be
	retaken whenever the application is linked to a newer consent.
	"""
	return {
		"first_name": profile.first_name,
		"last_name": profile.last_name,
		"phone_number": profile.phone_number or frappe.db.get_value("User", user, "mobile_no"),
		"administrative_area": profile.administrative_area,
		"region": profile.region,
		"woreda": profile.woreda,
		"kebele": profile.kebele,
		"farmer_id": profile.farmer_id,
	}


def _assert_consent_usable(consent_id, user):
	"""A consent nominated by the client must be the caller's own, approved, with data fetched.

	A consent id is a claim about identity verification, so it is never taken on the
	client's word.
	"""
	consent = frappe.db.get_value("A2C Consent Request", consent_id, ["status", "owner"], as_dict=True)
	if not consent:
		frappe.throw(_("Consent Request not found."), frappe.DoesNotExistError)
	if consent.owner != user:
		frappe.throw(_("Consent Request does not belong to you."), frappe.PermissionError)
	if not has_farmer_data(consent_id):
		frappe.throw(
			_("Consent Request is not approved, or the farmer's data has not been fetched under it."),
			frappe.ValidationError,
		)
	# One consent per application. Looked up across banks: bank-scope-exempt
	if frappe.db.exists("A2C Loan Application", {"consent_id": consent_id}):
		frappe.throw(_("Consent Request is already used by another application."), frappe.ValidationError)


def _unused_consent(user):
	"""A consent of the farmer's that no application is linked to yet; None if none.

	The one on their profile (the latest they started) if it is free, else their newest
	attempt that can still be used.
	"""
	current = frappe.db.get_value("A2C Farmer Profile", {"user": user}, "consent_id")
	consents = frappe.get_all(
		"A2C Consent Request",
		filters={"owner": user, "status": ("in", ["Pending OTP", "Approved"])},
		pluck="name",
		order_by="creation desc",
	)
	if current:
		consents.insert(0, current)
	if not consents:
		return None
	used = set(
		frappe.get_all(  # bank-scope-exempt: the farmer's own consents, whichever bank holds them
			"A2C Loan Application",
			filters={"consent_id": ("in", consents)},
			pluck="consent_id",
		)
	)
	return next((c for c in consents if c not in used), None)


def _assert_consent_is_own_fayda_id(consent_id, user):
	"""A2C-563: the consent has to be for the farmer's own Fayda ID.

	A consent approved by OTP proves the ID belongs to whoever answered it, so a farmer
	with no recorded ID yet takes the ID of their own approved consent.
	"""
	consent_fayda_id, consent_status = frappe.db.get_value(
		"A2C Consent Request", consent_id, ["farmer_fayda_id", "status"]
	) or (None, None)
	if not get_own_fayda_id(user) and consent_status == "Approved" and consent_fayda_id:
		bind_fayda_id(consent_fayda_id, user)
	assert_own_fayda_id(consent_fayda_id, user)


@route("/v1/applications", methods=("GET",), summary="List the farmer's applications", tier="farmer-app")
@validate_request(GetAllLoansSchema)
@handle_api_errors
@api_doc(summary="List the farmer's applications", tags=["Applications (Farmer Self-Service)"])
@require_permission("A2C Farmer Profile", "read")
def list_applications(**kwargs):
	"""Returns the farmer's own applications.

	The farmer-profile User Permission restricts this to applications
	matching the farmer's profile.
	"""
	frappe.has_permission("A2C Loan Application", "read", throw=True)

	page = kwargs.get("page") or 1
	page_size = kwargs.get("page_size") or 20
	offset = (page - 1) * page_size
	order_by = "creation desc"

	filters = {}
	if kwargs.get("status"):
		filters.update(resolve_status_filter(kwargs["status"]))

	count_res = frappe.get_list(
		"A2C Loan Application",
		filters=filters,
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
		ignore_permissions=False,
	)
	total_records = count_res[0].get("count") if count_res else 0

	records = frappe.get_list(
		"A2C Loan Application",
		filters=filters,
		fields=[
			"name as application_id",
			"external_id",
			"status",
			"stage_id",
			"stage_label",
			"loan_amount",
			"requested_amount",
			"loan_type",
			"loan_product",
			"loan_product_name",
			"bank",
			"creation",
			"submitted_at",
		],
		order_by=order_by,
		limit_start=offset,
		page_length=page_size,
		ignore_permissions=False,
	)

	build_status_payloads(records)
	_batch_resolve_loan_types(records)
	for r in records:
		r["loan_amount"] = _amount_or_none(r.get("loan_amount"))
		r["requested_amount"] = _amount_or_none(r.get("requested_amount"))
		r["creation"] = to_tz_aware_iso(r["creation"])
		r["submitted_at"] = to_tz_aware_iso(r["submitted_at"]) if r.get("submitted_at") else None

	pagination = {
		"page": page,
		"limit": page_size,
		"total": total_records,
		"total_pages": -(-total_records // page_size),
		"has_next": offset + page_size < total_records,
	}

	return success_response(
		data=records, message="Applications retrieved successfully", pagination=pagination
	)


@route("/v1/applications/<application_id>", methods=("GET",), summary="Get an application", tier="farmer-app")
@validate_request(LoanApplicationIDSchema)
@handle_api_errors
@api_doc(summary="Get an application", tags=["Applications (Farmer Self-Service)"])
@require_permission("A2C Farmer Profile", "read")
def get_application(**kwargs):
	"""Returns details of a specific application owned by the farmer."""
	application_id = kwargs.get("application_id")
	frappe.has_permission("A2C Loan Application", "read", doc=application_id, throw=True)

	doc = _get_app(application_id)
	status_info = status_payload(doc)

	data = {
		"application_id": doc.name,
		"external_id": doc.external_id,
		"bank": doc.bank,
		"first_name": doc.first_name,
		"last_name": doc.last_name,
		"phone_number": doc.phone_number,
		"farmer_id": doc.farmer_id,
		"fayda_id": doc.fayda_id,
		"consent_id": doc.consent_id,
		# True when the linked consent is approved with the farmer's data fetched: a
		# resumed draft can then be submitted without the farmer repeating the OTP.
		"consent_verified": has_farmer_data(doc.consent_id),
		"loan_type": _resolve_loan_type(doc),
		"loan_product": doc.loan_product,
		"loan_product_name": doc.loan_product_name,
		"requested_amount": _amount_or_none(doc.requested_amount),
		"loan_amount": _amount_or_none(doc.loan_amount),
		"loan_reason": doc.loan_reason,
		"status": status_info["status"],
		"stage_id": status_info["stage_id"],
		"sequence": status_info["sequence"],
		"is_terminal": status_info["is_terminal"],
		"is_successful": status_info["is_successful"],
		"current_step": cint(doc.current_step),
		"loan_officer": doc.loan_officer,
		"creation": to_tz_aware_iso(doc.creation),
		"submitted_at": to_tz_aware_iso(doc.submitted_at) if doc.submitted_at else None,
	}

	raw_data = get_application_registry_data(doc)
	data["farmer_data"] = raw_data or {}
	data["registry_view"] = build_registry_view(raw_data)

	return success_response(data=data, message="Application retrieved successfully")


@route(
	"/v1/applications/<application_id>",
	methods=("PATCH",),
	summary="Update a draft application",
	tier="farmer-app",
)
@validate_request(UpdateFarmerApplicationSchema)
@handle_api_errors
@api_doc(summary="Update a draft application", tags=["Applications (Farmer Self-Service)"])
@require_permission("A2C Loan Application", "write")
def update_application(**kwargs):
	"""Allows a farmer to update their draft application.

	`consent_request` re-links the draft to a consent the farmer completed after saving
	it, for example when the consent the draft was saved with has since expired.
	"""
	application_id = kwargs.get("application_id")
	frappe.has_permission("A2C Loan Application", "write", doc=application_id, throw=True)

	doc = _get_app(application_id)
	if doc.status != draft_state():
		frappe.throw(_("Only draft applications can be updated."), frappe.ValidationError)

	changed = False
	consent_id = kwargs.get("consent_request")
	if consent_id and consent_id != doc.consent_id:
		user = frappe.session.user
		_assert_consent_usable(consent_id, user)
		_assert_consent_is_own_fayda_id(consent_id, user)
		doc.consent_id = consent_id
		# The consent webhook wrote the newer registry data to the profile; the draft's
		# copy still holds what the old consent fetched.
		profile_name = frappe.db.get_value(
			"A2C Farmer Profile", {"user": user, **FILLED_PROFILE_FILTER}, "name"
		)
		if profile_name:
			doc.update(_profile_snapshot(frappe.get_doc("A2C Farmer Profile", profile_name), user))
		changed = True
	if kwargs.get("requested_amount") is not None:
		doc.requested_amount = kwargs["requested_amount"]
		doc.loan_amount = kwargs["requested_amount"]
		changed = True
	if kwargs.get("loan_reason") is not None:
		doc.loan_reason = kwargs["loan_reason"]
		changed = True

	if changed:
		doc.save()

	return success_response(message="Application updated successfully")


@route("/v1/applications", methods=("POST",), summary="Create a draft application", tier="farmer-app")
@validate_request(CreateFarmerApplicationSchema)
@handle_api_errors
@api_doc(summary="Create a draft application", tags=["Applications (Farmer Self-Service)"])
@require_permission("A2C Loan Application", "create")
@idempotent
def create_application(**kwargs):
	"""Creates a draft application for the farmer."""
	user = frappe.session.user
	# The empty profile a first Fayda lookup creates (A2C-563) does not count: the
	# application copies the farmer's details from it, which consent has not filled yet.
	profile_name = frappe.db.get_value("A2C Farmer Profile", {"user": user, **FILLED_PROFILE_FILTER}, "name")
	if not profile_name:
		frappe.throw(_("You must have a Farmer Profile to create an application."), frappe.ValidationError)

	product = frappe.get_doc("A2C Loan Product", kwargs["loan_product"])
	assert_product_selectable(product.name, product.status, product.bank)

	# One self-service draft per product: a farmer saving again resumes the
	# draft they have (PATCH) instead of starting a second one. The profile row lock
	# makes two concurrent creates for the same farmer queue up behind this check.
	frappe.db.get_value("A2C Farmer Profile", profile_name, "name", for_update=True)
	existing = frappe.db.get_value(
		"A2C Loan Application",
		{
			"farmer_profile": profile_name,
			"loan_product": product.name,
			"application_source": "Self Service",
			"status": draft_state(),
		},
		"name",
	)
	if existing:
		raise DraftAlreadyExists(
			_("You already have a draft application for this loan product. Resume it instead."),
			existing,
		)

	profile = frappe.get_doc("A2C Farmer Profile", profile_name)

	# A caller may nominate the consent they just completed; otherwise take their newest
	# one not yet used. Either way it is linked to the draft, so a resumed draft does not
	# send the farmer through the OTP again.
	consent_id = kwargs.get("consent_request")
	if consent_id:
		_assert_consent_usable(consent_id, user)
	else:
		consent_id = _unused_consent(user)

	if consent_id:
		_assert_consent_is_own_fayda_id(consent_id, user)

	# A draft may be saved before the amount is known. The doctype requires the
	# amount fields, so "not entered" is stored as 0 and reported as null (see
	# _amount_or_none); submit_application refuses an application still at 0.
	requested_amount = kwargs.get("requested_amount") or 0

	# Self-service applications carry no lead. A lead is the Development Agent's
	# CRM record for a farmer they are working, and everything hanging off it --
	# audit events, visit schedules, credit information, the Verified gate -- is
	# part of that agent-operated pipeline. A farmer applying directly is not being
	# worked by an agent, so there is nothing for those records to describe.
	# `application_source` is what keeps the two pipelines apart; see
	# loan_application_scope_query.
	app = frappe.get_doc(
		{
			"doctype": "A2C Loan Application",
			"application_source": "Self Service",
			"farmer_profile": profile.name,
			"bank": product.bank,
			"loan_product": product.name,
			"requested_amount": requested_amount,
			"loan_amount": requested_amount,
			"loan_reason": kwargs.get("loan_reason"),
			"consent_id": consent_id,
			"status": draft_state(),
			"current_step": 1,
			**_profile_snapshot(profile, user),
		}
	)
	app.insert(ignore_permissions=False)

	return success_response(data={"application_id": app.name}, message="Application created successfully")


@route(
	"/v1/applications/<application_id>/submit",
	methods=("POST",),
	summary="Submit an application to the bank",
	tier="farmer-app",
)
@validate_request(LoanApplicationIDSchema)
@handle_api_errors
@api_doc(summary="Submit an application to the bank", tags=["Applications (Farmer Self-Service)"])
@require_permission("A2C Loan Application", "write")
@idempotent
def submit_application(**kwargs):
	"""Submits a draft application to the bank (moves it to the state the workflow's Submit leads to).

	The application has to be linked to a consent: the bank reads the farmer's data through it.
	"""
	application_id = kwargs.get("application_id")
	frappe.has_permission("A2C Loan Application", "write", doc=application_id, throw=True)

	doc = _get_app(application_id)
	if doc.status != draft_state():
		frappe.throw(_("Only draft applications can be submitted."), frappe.ValidationError)
	if not doc.consent_id:
		frappe.throw(
			_("Link a consent request to the application before submitting it."), frappe.MandatoryError
		)
	consent_status = frappe.db.get_value("A2C Consent Request", doc.consent_id, "status")
	if consent_status != "Approved":
		frappe.throw(
			_("The linked consent request is not approved (currently {0}).").format(
				consent_status or "Missing"
			),
			frappe.ValidationError,
		)
	# A draft can be saved without an amount (see create_application); a bank cannot act on one.
	if flt(doc.requested_amount) <= 0:
		frappe.throw(
			_("Enter the requested loan amount before submitting the application."),
			frappe.ValidationError,
		)
	# A saved draft can wait while its product or bank is suspended, so the check
	# create_application made is repeated. Self-service only: agent applications were
	# never held to it (A2C-575 left the doctype without a product check).
	if doc.application_source == "Self Service" and doc.loan_product:
		product = frappe.db.get_value("A2C Loan Product", doc.loan_product, ["status", "bank"], as_dict=True)
		if not product:
			frappe.throw(
				_("Loan Product {0} is not active.").format(doc.loan_product), frappe.ValidationError
			)
		assert_product_selectable(doc.loan_product, product.status, product.bank)

	from oan_a2c.a2c_marketplace.stages import get_initial_pipeline_stage

	initial_stage = get_initial_pipeline_stage(doc.bank)
	if initial_stage:
		doc.db_set("stage_id", initial_stage["stage_id"])
		doc.db_set("stage_label", initial_stage["label"])

	apply_status_transition(doc, entry_state())
	submitted_at = now_datetime()
	doc.db_set("submitted_at", submitted_at)

	from oan_a2c.oan_messaging.notify import notify_application

	notify_application(doc, "application_submitted")
	# The bank's bell: the stage and status are written with db_set, which on_update cannot see.
	doc.notify_submitted()

	return success_response(
		data={"submitted_at": to_tz_aware_iso(submitted_at)},
		message="Application submitted successfully",
	)
