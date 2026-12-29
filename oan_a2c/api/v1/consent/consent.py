import base64
import binascii
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	api_doc,
	error_response,
	handle_api_errors,
	rate_limit_per_user,
	success_response,
	to_tz_aware_iso,
	validate_request,
)
from pydantic import BaseModel, Field

from oan_a2c.a2c_marketplace.farmer_identity import (
	assert_own_fayda_id,
	bind_fayda_id,
	get_own_fayda_id,
	is_own_id,
	is_profile_id,
	is_same_fayda_id,
	refuse_not_own_fayda_id,
)
from oan_a2c.a2c_marketplace.lead_status import REJECTED, terminal_lead_statuses
from oan_a2c.a2c_marketplace.lead_workflow import set_lead_status, verify_lead_on_consent
from oan_a2c.a2c_marketplace.permissions import assert_can_work_lead
from oan_a2c.api.v1.webhook_consent_data import validate_and_enqueue_consent

from .bene360 import extract_profile_fields
from .openg2p_client import CM_ERROR_MESSAGES, CMRequestError, OpenG2PClient, otp_counts
from .utils import generate_consent_receipt

route = prefixed("/api")

# ─── Pydantic Validation Schemas ──────────────────────────────────────────────


class FarmerSearchRecord(BaseModel):
	id: str
	name: str | None = None
	mobile: str | None = None
	phone: str | None = Field(None, description="Masked: the full number is shared only after consent.")
	profile_image_url: str | None = None
	type: str
	register_id: str | None = None
	eligible: bool | None = None
	reason: str | None = None
	location: dict[str, str | None] = Field(
		default_factory=dict,
		description="The farmer's place name per configured location level, broadest first.",
	)


class LocationWarning(BaseModel):
	message: str
	farmer_location: dict[str, str | None]
	agent_location: dict[str, str | None]


class FarmerSearchData(BaseModel):
	farmer: FarmerSearchRecord
	location_warning: LocationWarning | None = Field(
		None,
		description="Set when the farmer is outside the signed-in Development Agent's area. "
		"A notice only: the agent can still continue.",
	)


class SearchFarmerSchema(BaseModel):
	fayda_id: str = Field(..., min_length=1)
	lead_id: str | None = None


class RequestOTPSchema(BaseModel):
	fayda_id: str = Field(..., min_length=1)
	lead_id: str | None = None
	idempotency_key: str | None = None
	consent_type: Literal["specific", "baseline"] | None = None
	consent_reason_id: int | None = None
	validity_months: int | None = Field(default=None, ge=1, le=120)
	allowed_data_field_ids: list[int] | None = None


class VerifyOTPSchema(BaseModel):
	lead_id: str | None = None
	otp_code: str = Field(..., min_length=1)
	transaction_id: str | None = None
	consent_request: str = Field(..., min_length=1)


class ResendOTPSchema(BaseModel):
	lead_id: str | None = None
	consent_request: str = Field(..., min_length=1)


class UploadEvidenceSchema(BaseModel):
	lead_id: str | None = None
	consent_request: str = Field(..., min_length=1)
	filename: str = Field(..., min_length=1)
	content_base64: str = Field(..., min_length=1)
	# "signed_form" or "other": the Consent Manager rejects anything else.
	kind: str = "signed_form"


class SubmitConsentSchema(BaseModel):
	lead_id: str | None = None
	consent_request: str = Field(..., min_length=1)
	consent_type: str | None = "specific"
	# Optional: the OTP itself is the farmer's consent now. When sent, the signed
	# form is kept as a local record on the lead / consent request.
	consent_form_filename: str | None = None
	consent_form_base64: str | None = None
	# Deprecated: purpose, data scopes and validity are now set on request_otp
	# (POST /v1/consent/requests). Still accepted here so older clients don't 400.
	consent_reason_id: int | None = None
	validity_months: int | None = None
	allowed_data_field_ids: list[int] | None = None


class GetConsentAllowedFieldsSchema(BaseModel):
	pass


def _acts_for_self() -> bool:
	"""A farmer raising consent on their own behalf: may raise a consent request but, unlike
	staff, holds no right on A2C Lead, so there is no lead for the request to hang off."""
	return frappe.has_permission("A2C Consent Request", "create") and not frappe.has_permission(
		"A2C Lead", "read"
	)


def _get_farmer_preview_from_lead(lead_id):
	"""Reconstruct a farmer preview dict from the lead's linked Farmer Profile."""
	farmer_profile_name = frappe.db.get_value("A2C Lead", lead_id, "farmer_profile")
	if farmer_profile_name:
		profile = frappe.get_doc("A2C Farmer Profile", farmer_profile_name)
		return {
			"given_name": profile.first_name,
			"family_name": profile.last_name,
			"email": profile.email,
			"phone_no": [profile.phone_number] if profile.phone_number else [],
		}
	return {}


# ─── Private helpers ──────────────────────────────────────────────────────────


def _lock_consent_request(consent_request, expected_status):
	"""Row-lock the A2C Consent Request and check it is in `expected_status`."""
	# Pessimistic lock to prevent race conditions
	status = frappe.db.get_value("A2C Consent Request", consent_request, "status", for_update=True)
	if not status:
		frappe.throw(
			_("A2C Consent Request '{0}' not found.").format(consent_request), frappe.DoesNotExistError
		)

	cr_doc = frappe.get_doc("A2C Consent Request", consent_request)
	if cr_doc.status != expected_status:
		frappe.throw(
			_("A2C Consent Request '{0}' must be in status '{1}'. Current status: '{2}'.").format(
				consent_request, expected_status, cr_doc.status
			),
			frappe.ValidationError,
		)
	if not cr_doc.otp_transaction_id:
		frappe.throw(
			_("Transaction ID is missing for consent request '{0}'.").format(consent_request),
			frappe.ValidationError,
		)
	return cr_doc


def _lead_for_consent_request(cr_doc, claimed_lead_id=None) -> str | None:
	"""The lead a consent request belongs to, taken from the request itself.

	`lead_id` is an optional request parameter, so it can never be the thing that
	decides which lead is written to -- a caller that simply omits it must not
	thereby skip the ownership check. The server-side link is authoritative; a
	client-supplied `lead_id` is only ever accepted as an assertion to verify.

	Returns None for a self-service consent, which is legitimately lead-less.
	"""
	actual = cr_doc.reference_name if cr_doc.reference_doctype == "A2C Lead" else None
	if claimed_lead_id and claimed_lead_id != actual:
		frappe.throw(_("Consent Request does not belong to the specified lead."), frappe.ValidationError)
	return actual


LEAD_REJECTED_MESSAGE = "This lead has been rejected."
# consent-management otp_consent_service.py
CM_FAILURE_LIMIT_NOTE = "OTP failure limit reached"
# consent-management config.py otp_resend_cooldown_sec. The Consent Manager applies it per
# request only, so it is checked here when one request replaces another.
RESEND_COOLDOWN = timedelta(seconds=60)


def _refuse_rejected_lead(lead_id):
	"""A2C-571: a rejected lead is closed. It cannot be used to look up a farmer
	or to take any consent step, so the registry is never queried for it."""
	if frappe.db.get_value("A2C Lead", lead_id, "status") == "Rejected":
		frappe.throw(_(LEAD_REJECTED_MESSAGE), frappe.ValidationError)


def _norm(name) -> str:
	return " ".join(str(name or "").casefold().split())


def _location_warning(farmer_location, agent_location) -> dict | None:
	"""A notice when the farmer lives outside the agent's area, else None.

	The levels are the keys of `farmer_location`, broadest first (settings `location_levels`).
	Only a warning: assignments in the registry can lag the field, so the agent is never
	blocked. Every level is compared, not just the lowest, because names repeat across the
	level above (the same kebele name in two woredas). Nothing is said unless both sides have
	a name for the lowest level; a broader level missing on either side is not held against them.
	"""
	levels = list(farmer_location)
	if not levels or not (farmer_location[levels[-1]] and agent_location.get(levels[-1])):
		return None
	if all(
		not (farmer_location[level] and agent_location.get(level))
		or _norm(farmer_location[level]) == _norm(agent_location[level])
		for level in levels
	):
		return None
	return {
		"message": _("This farmer is registered in a different area from yours. You can still continue."),
		"farmer_location": farmer_location,
		"agent_location": agent_location,
	}


def _lookup_own_record(fayda_id) -> dict:
	"""Registry lookup for a farmer searching for themselves (A2C-563).

	Another person's ID is refused before the registry is asked, and an ID the
	registry does not know gets the same answer, so the reply never says whether
	someone else exists. The first ID the registry finds becomes the farmer's own.
	"""
	own = get_own_fayda_id()
	if own and not is_own_id(fayda_id):
		refuse_not_own_fayda_id()

	try:
		farmer = OpenG2PClient().lookup_beneficiary(fayda_id)
	except frappe.DoesNotExistError:
		refuse_not_own_fayda_id()

	if not own:
		bind_fayda_id(fayda_id)
	return farmer


# 1 ───────────────────────────────────────────────────────────────────────────
@route(
	"/v1/consent/farmers",
	methods=("GET",),
	summary="Look up farmer by Fayda ID",
	tier="bank-partner-standard",
)
@validate_request(SearchFarmerSchema)
@handle_api_errors
@api_doc(
	summary="Look up farmer by Fayda ID",
	tags=["Consent Management"],
	response_model=FarmerSearchData,
)
@rate_limit_per_user(limit=20, window=60)
def search_farmer(**kwargs):
	"""Find a farmer by Fayda ID. → staff API search_in_a_register"""
	fayda_id = kwargs.get("fayda_id")
	lead_id = kwargs.get("lead_id")

	if lead_id:
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		assert_can_work_lead()
		_refuse_rejected_lead(lead_id)
	else:
		# No lead means the self-service (B2C) entry point: the farmer is doing the
		# Fayda lookup that precedes request_otp, before any record exists. Farmers hold
		# no DocPerm on A2C Lead, so they are admitted by their right to raise a consent.
		if not frappe.has_permission("A2C Consent Request", "create"):
			frappe.throw(_("Not permitted to search farmer profile"), frappe.PermissionError)

	if not lead_id and _acts_for_self():
		farmer = _lookup_own_record(fayda_id)
	else:
		farmer = OpenG2PClient().lookup_beneficiary(fayda_id)

	location_warning = None
	# Only a DA has a DA-ID (the IAM `da_id` claim), so no role check is needed.
	da_id = frappe.db.get_value("User", frappe.session.user, "da_registry_id")
	if da_id:
		agent_location = OpenG2PClient().lookup_agent_location(da_id)
		location_warning = _location_warning(farmer.get("location") or {}, agent_location)

	return success_response(
		data={
			"location_warning": location_warning,
			"farmer": {
				"id": farmer["internal_record_id"],
				"name": farmer.get("record_name"),
				"mobile": None,
				"phone": farmer.get("phone"),
				"profile_image_url": farmer.get("image_url"),
				"type": "national_id",
				"register_id": farmer.get("register_id"),
				"eligible": farmer.get("eligible"),
				"reason": farmer.get("reason"),
				"location": farmer.get("location") or {},
			},
		},
		message="Farmer found successfully.",
	)


# 2 ───────────────────────────────────────────────────────────────────────────
@route(
	"/v1/consent/partners/me/allowed-field-ids",
	methods=("GET",),
	summary="List partner allowed data field IDs",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="List partner allowed data field IDs", tags=["Consent Management"])
def get_partner_allowed_data_field_ids():
	"""IDs of the data scopes the partner may request (positions in
	get_consent_allowed_fields). → Consent Manager bindings"""
	scopes = [s for b in OpenG2PClient().get_bindings() for s in b["allowed_data_scopes"]]
	return success_response(
		data={"allowed_data_field_ids": list(range(1, len(scopes) + 1))},
		message="Allowed data field IDs retrieved successfully.",
	)


_ISO_DURATION_RE = re.compile(
	r"^P(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?$"
)


def _parse_iso_duration(duration: str | None) -> timedelta | None:
	"""Match Consent Manager's coarse ISO-8601 duration conversion (1Y=365d, 1M=30d)."""
	if not duration:
		return None
	match = _ISO_DURATION_RE.match(duration.strip())
	if not match:
		return None
	parts = {k: int(v) for k, v in match.groupdict().items() if v}
	if not parts:
		return None
	return timedelta(
		days=parts.get("years", 0) * 365
		+ parts.get("months", 0) * 30
		+ parts.get("weeks", 0) * 7
		+ parts.get("days", 0)
	)


def _options_fingerprint(kwargs: dict) -> dict:
	field_ids = kwargs.get("allowed_data_field_ids")
	return {
		"consent_type": kwargs.get("consent_type"),
		"consent_reason_id": kwargs.get("consent_reason_id"),
		"validity_months": kwargs.get("validity_months"),
		# A set, as in _same_selection: order and repeats do not change what is asked for.
		"allowed_data_field_ids": None if field_ids is None else sorted(set(field_ids)),
	}


def _resolve_consent_options(
	client: OpenG2PClient, kwargs: dict
) -> tuple[str | None, dict[str, list[str]] | None, int | None]:
	"""Resolve and validate purpose, scoped data fields, and validity from RequestOTPSchema."""
	consent_type = kwargs.get("consent_type")
	consent_reason_id = kwargs.get("consent_reason_id")
	validity_months = kwargs.get("validity_months")
	allowed_data_field_ids = kwargs.get("allowed_data_field_ids")

	if consent_type == "baseline" and allowed_data_field_ids is not None:
		frappe.throw(
			_("Cannot specify allowed_data_field_ids when consent_type is baseline."),
			frappe.ValidationError,
		)
	if consent_type == "specific" and allowed_data_field_ids is None:
		frappe.throw(
			_("allowed_data_field_ids is required when consent_type is specific."),
			frappe.ValidationError,
		)

	needs_bindings = (
		consent_reason_id is not None or allowed_data_field_ids is not None or validity_months is not None
	)
	bindings = client.get_bindings() if needs_bindings else []

	purpose: str | None = None
	if consent_reason_id is not None:
		purposes = list(dict.fromkeys(p for b in bindings for p in b["allowed_purposes"]))
		if not (1 <= consent_reason_id <= len(purposes)):
			frappe.throw(_("Invalid consent reason."), frappe.ValidationError)
		purpose = purposes[consent_reason_id - 1]

	effective_purpose = purpose or client.settings.purpose_code or "loan_origination"

	selected_scopes: dict[str, list[str]] | None = None
	if consent_type != "baseline" and allowed_data_field_ids is not None:
		if not allowed_data_field_ids:
			frappe.throw(_("Select at least one data field."), frappe.ValidationError)
		all_scopes = [(b, s) for b in bindings for s in b["allowed_data_scopes"]]
		selected_scopes = {}
		for field_id in allowed_data_field_ids:
			if not (1 <= field_id <= len(all_scopes)):
				frappe.throw(_("Invalid data field selection."), frappe.ValidationError)
			binding, scope = all_scopes[field_id - 1]
			allowed_purposes = binding.get("allowed_purposes") or []
			if allowed_purposes and effective_purpose not in allowed_purposes:
				frappe.throw(
					_("Data field '{0}' is not allowed for purpose '{1}'.").format(scope, effective_purpose),
					frappe.ValidationError,
				)
			controller = binding["data_controller"]
			scopes_for_ctrl = selected_scopes.setdefault(controller, [])
			if scope not in scopes_for_ctrl:
				scopes_for_ctrl.append(scope)

	if validity_months is not None and bindings:
		if selected_scopes is not None:
			active_bindings = [b for b in bindings if b["data_controller"] in selected_scopes]
		else:
			active_bindings = [
				b
				for b in bindings
				if (not (b.get("allowed_purposes") or []) or effective_purpose in b["allowed_purposes"])
				and b.get("allowed_data_scopes")
			]
		limits = [
			parsed
			for b in active_bindings
			if (parsed := _parse_iso_duration(b.get("max_validity_duration"))) is not None
		]
		if limits:
			min_limit = min(limits)
			requested_td = timedelta(days=validity_months * 30)
			if requested_td > min_limit:
				frappe.throw(
					_("Requested validity ({0} days) exceeds the maximum allowed ({1} days).").format(
						requested_td.days, min_limit.days
					),
					frappe.ValidationError,
				)

	return purpose, selected_scopes, validity_months


def _fail_consent_for_otp(consent_request, lead_id, error_code, cm_state):
	"""Close a consent request whose OTP attempts are used up and reject its lead.

	Returns (does not throw), so the transaction commits.
	"""
	frappe.db.set_value("A2C Consent Request", consent_request, "status", "Failed")
	lead_rejected = False
	lead_status = None
	if lead_id:
		current_status = frappe.db.get_value("A2C Lead", lead_id, "status")
		if current_status and current_status not in terminal_lead_statuses():
			lead_rejected = set_lead_status(lead_id, REJECTED, reason="OTP verification failed")
			lead_status = REJECTED
		else:
			lead_status = current_status
	frappe.response["http_status_code"] = 429
	return error_response(
		message=_("Too many incorrect attempts. Consent could not be verified."),
		code="OTP_VERIFICATION_FAILED",
		details={
			"error_code": error_code,
			**otp_counts(cm_state),
			"otp_attempts_left": 0,
			"consent_request_status": "Failed",
			"lead_rejected": lead_rejected,
			"lead_status": lead_status,
		},
	)


def _open_consent_request(lead_id, fayda_id, linked_fayda, linked_farmer):
	"""The lead's newest consent request still waiting for this farmer's OTP, or None.

	Both reads lock: the lead row so that two request_otp calls for one lead cannot each
	open a consent request, and the consent requests so that the second call sees the first's.
	"""
	frappe.db.get_value("A2C Lead", lead_id, "name", for_update=True)
	rows = frappe.db.get_values(
		"A2C Consent Request",
		{"reference_doctype": "A2C Lead", "reference_name": lead_id, "status": "Pending OTP"},
		[
			"name",
			"farmer_fayda_id",
			"otp_transaction_id",
			"otp_failures_carried",
			"otp_sends_carried",
			"otp_sends_left_at_cancel",
			"otp_last_sent_at",
		],
		order_by="creation desc",
		for_update=True,
		as_dict=True,
	)
	for row in rows:
		if not row.otp_transaction_id:
			continue
		# A linked lead has one farmer, who may be named by either of their IDs.
		if linked_fayda:
			if is_profile_id(row.farmer_fayda_id, linked_fayda, linked_farmer):
				return row
		elif is_same_fayda_id(row.farmer_fayda_id, fayda_id):
			return row
	return None


def _code_is_usable(cm_state) -> bool:
	"""True when the last code sent can still be verified."""
	expires_at = cm_state.get("otp_expires_at")
	if not expires_at or otp_counts(cm_state)["otp_attempts_left"] == 0:
		return False
	expires = datetime.fromisoformat(expires_at)
	return (expires if expires.tzinfo else expires.replace(tzinfo=UTC)) > datetime.now(UTC)


def _cancelled_for_wrong_codes(cm_state) -> bool:
	"""True when the Consent Manager closed the request at its wrong-code limit.

	It also cancels a request on a manual cancel and when the first code could not be sent,
	neither of which says anything about the farmer.
	"""
	return cm_state.get("status") == "cancelled" and (
		cm_state.get("otp_failures_left") == 0 or cm_state.get("verification_note") == CM_FAILURE_LIMIT_NOTE
	)


def _carry(cm_state, consent_request) -> dict:
	"""`cm_state` with what the requests this one replaced had used taken off.

	The Consent Manager counts wrong codes and sends per request, so a replacement starts
	from zero there.
	"""
	state = dict(cm_state)
	for key, field in (
		("otp_failures_left", "otp_failures_carried"),
		("otp_sends_left", "otp_sends_carried"),
	):
		used = consent_request.get(field) or 0
		if used and state.get(key) is not None:
			state[key] = max(0, state[key] - used)
	return state


def _refused(error_code, details) -> CMRequestError:
	"""A refusal made here that reads like the Consent Manager's own."""
	return CMRequestError(_(CM_ERROR_MESSAGES[error_code]), error_code=error_code, details=details)


def _open_cm_request(client, open_request):
	"""The Consent Manager's copy of an open consent request, or None if it has none."""
	try:
		return client.get_consent_request(open_request.otp_transaction_id)
	except frappe.DoesNotExistError:
		frappe.clear_last_message()
		return None


def _same_selection(client, cm_request, options) -> bool:
	"""True when `options` ask for what `cm_request` already asks for, in any order."""
	purpose, selected_scopes, validity_months = options
	purpose = purpose or client.settings.purpose_code or "loan_origination"

	def fields(grants):
		return {(g["data_controller"], scope) for g in grants for scope in g["data_scopes"]}

	valid_from, valid_until = cm_request.get("valid_from"), cm_request.get("valid_until")
	days = None
	if valid_from and valid_until:
		period = datetime.fromisoformat(valid_until) - datetime.fromisoformat(valid_from)
		days = round(period.total_seconds() / 86400)

	return (
		(cm_request.get("purpose") or {}).get("code") == purpose
		and fields(cm_request.get("grants") or []) == fields(client.otp_grants(purpose, selected_scopes))
		and days == (validity_months * 30 if validity_months is not None else None)
	)


def _sends_left_at_replacement(open_request, cm_open) -> int | None:
	"""The Consent Manager's own count of sends left on a request about to be replaced.

	It reports none left once a request is no longer pending, so for a request cancelled
	by an earlier, unfinished replacement the count saved then is used.
	"""
	if cm_open and cm_open["status"] == "pending":
		return cm_open.get("otp_sends_left")
	saved = open_request.otp_sends_left_at_cancel
	return int(saved) if saved else None


def _refuse_replacement(open_request, cm_open, sends_left):
	"""A replacement sends a code, so the send cap and cooldown carry over to it."""
	details = otp_counts(_carry(cm_open or {}, open_request))
	if sends_left is not None and sends_left - (open_request.otp_sends_carried or 0) <= 0:
		raise _refused("resend_limit_reached", details)
	sent_at = open_request.otp_last_sent_at
	if sent_at and now_datetime() < get_datetime(sent_at) + RESEND_COOLDOWN:
		raise _refused("resend_too_soon", details)


def _cancel_replaced_request(client, replaced):
	"""Cancel at the Consent Manager so the old code stops working, or refuse to go on."""
	try:
		client.cancel_consent_request(replaced.otp_transaction_id)
	except Exception as exc:
		frappe.clear_messages()
		frappe.logger().warning(f"Could not cancel consent request {replaced.name} at OpenG2P: {exc}")
		raise CMRequestError(
			_("The previous code could not be cancelled, so no new code was sent. Please try again."),
			error_code="cancel_failed",
		) from exc


def _resend_open_request(client, open_request, cm_open, lead_id):
	"""Send a new code on a lead's open consent request, so that the Consent Manager's
	count of wrong codes carries over when the page is closed and reopened.

	Returns (response, sent_or_still_usable), or None when the Consent Manager no longer
	holds the request open and a new one has to be raised.
	"""
	frappe.has_permission("A2C Consent Request", "write", doc=open_request.name, throw=True)
	message = _("OTP sent successfully. Proceed to verify OTP.")
	try:
		if open_request.otp_sends_carried and _carry(cm_open, open_request).get("otp_sends_left") == 0:
			raise _refused("resend_limit_reached", otp_counts(cm_open))
		cm_request = client.resend_otp(open_request.otp_transaction_id)
		frappe.db.set_value("A2C Consent Request", open_request.name, "otp_last_sent_at", now_datetime())
	except frappe.DoesNotExistError:
		frappe.clear_last_message()
		return None
	except CMRequestError as exc:
		try:
			cm_request = client.get_consent_request(open_request.otp_transaction_id)
		except frappe.DoesNotExistError:
			frappe.clear_last_message()
			return None
		if _cancelled_for_wrong_codes(cm_request):
			failed = _fail_consent_for_otp(
				open_request.name, lead_id, "otp_failure_limit_reached", cm_request
			)
			return failed, False
		if cm_request["status"] != "pending":
			return None
		# No new code, but the farmer may still hold one that works.
		refused_resend = exc.error_code in ("resend_too_soon", "resend_limit_reached")
		if exc.details:
			exc.details = otp_counts(_carry(exc.details, open_request))
		if not (refused_resend and _code_is_usable(cm_request)):
			raise
		message = _("A code was already sent. Enter it to continue.")

	frappe.db.set_value("A2C Lead", lead_id, "consent_id", open_request.name, update_modified=False)
	response = success_response(
		data={
			"consent_request": open_request.name,
			"transaction_id": open_request.otp_transaction_id,
			"masked_phone": cm_request.get("otp_channel") or "XXXX",
			"otp_expires_at": cm_request.get("otp_expires_at"),
			**otp_counts(_carry(cm_request, open_request)),
		},
		message=message,
	)
	return response, True


def _cache_otp_response(idempotency_key, kwargs, response, consent_request):
	if not idempotency_key:
		return
	frappe.cache().set_value(f"idempotency:request_otp:{idempotency_key}", response, expires_in_sec=86400)
	frappe.cache().set_value(
		f"idempotency:request_otp_opts:{idempotency_key}",
		_options_fingerprint(kwargs),
		expires_in_sec=86400,
	)
	frappe.cache().set_value(
		f"idempotency_consent_req:{idempotency_key}", consent_request, expires_in_sec=86400
	)
	frappe.cache().delete_value(f"lock:request_otp:{idempotency_key}")


# 3 ───────────────────────────────────────────────────────────────────────────
@route(
	"/v1/consent/otp",
	methods=("POST",),
	summary="Request OTP for farmer consent",
	tier="bank-partner-standard",
)
@validate_request(RequestOTPSchema)
@handle_api_errors
@api_doc(summary="Request OTP for farmer consent", tags=["Consent Management"])
@rate_limit_per_user(limit=5, window=60)
def request_otp(**kwargs):
	"""Open a pending consent request; the Consent Manager sends the farmer an OTP.

	A lead that already has one open for this farmer gets a new code on it instead, if the
	purpose, data fields and validity asked for are the same. If any differ, a new request is
	opened and the old one is closed; wrong codes already used still count against the lead.
	"""
	fayda_id = kwargs.get("fayda_id")
	lead_id = kwargs.get("lead_id")
	idempotency_key = kwargs.get("idempotency_key")

	if lead_id:
		lead_status = frappe.db.get_value("A2C Lead", lead_id, "status")
		if not lead_status:
			frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
		if lead_status == "Rejected":
			frappe.throw(_(LEAD_REJECTED_MESSAGE), frappe.ValidationError)
		# Consent remains allowed until the lead is rejected or its loan application is
		# Disbursed/Rejected (terminal states).
		if lead_status in terminal_lead_statuses():
			frappe.throw(
				_("Cannot request new consent because the lead is already {0}.").format(_(lead_status)),
				frappe.ValidationError,
			)
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		assert_can_work_lead()
		linked_profile = frappe.db.get_value("A2C Lead", lead_id, "farmer_profile")
		linked_fayda, linked_farmer = (
			frappe.db.get_value("A2C Farmer Profile", linked_profile, ["fayda_id", "farmer_id"])
			if linked_profile
			else (None, None)
		)
		if linked_fayda and not is_profile_id(fayda_id, linked_fayda, linked_farmer):
			frappe.throw(
				_("The ID does not match the farmer linked to this lead."),
				frappe.ValidationError,
			)
	elif not _acts_for_self():
		# Every consent request must be anchored to an identity: the farmer's own
		# account for self-service, or a lead when raised on their behalf. Without
		# either, nothing links the request to a lead or a profile afterwards -- the
		# webhook cannot resolve which profile to write, and the record is
		# unreachable by every consent lookup on A2C Loan Application.
		#
		# This is also the role gate for the lead-less path (mirroring search_farmer):
		# a farmer may raise consent for themselves, and anyone acting for a farmer
		# must name a lead, which the write check above then holds them to. Callers
		# who are neither -- a Bank Agent, say -- fail both branches.
		frappe.throw(
			_("lead_id is required when requesting consent on a farmer's behalf."),
			frappe.ValidationError,
		)
	else:
		# A2C-563: a farmer raises consent only for their own Fayda ID. Once an ID
		# is recorded on their profile, any other ID is refused before the
		# idempotency cache so a replayed key cannot return another ID's consent.
		if get_own_fayda_id():
			assert_own_fayda_id(fayda_id)

	# Idempotency lock & check using Redis cache
	if idempotency_key:
		lock_key = f"lock:request_otp:{idempotency_key}"
		if frappe.cache().get_value(lock_key):
			frappe.throw(_("Request in progress, please retry in a moment."), frappe.ValidationError)
		frappe.cache().set_value(lock_key, "1", expires_in_sec=10)

		# Check cached response
		cached_opts = frappe.cache().get_value(f"idempotency:request_otp_opts:{idempotency_key}")
		cached_res = frappe.cache().get_value(f"idempotency:request_otp:{idempotency_key}")
		if cached_res:
			frappe.cache().delete_value(lock_key)
			if cached_opts is not None and cached_opts != _options_fingerprint(kwargs):
				frappe.throw(
					_("Idempotency key reused with different consent options."),
					frappe.ValidationError,
				)
			return cached_res

		# Check existing mapping in cache
		existing_req_name = frappe.cache().get_value(f"idempotency_consent_req:{idempotency_key}")
		if existing_req_name:
			txn_id = frappe.db.get_value("A2C Consent Request", existing_req_name, "otp_transaction_id")
			frappe.cache().delete_value(lock_key)
			if cached_opts is not None and cached_opts != _options_fingerprint(kwargs):
				frappe.throw(
					_("Idempotency key reused with different consent options."),
					frappe.ValidationError,
				)
			return success_response(
				data={
					"consent_request": existing_req_name,
					"transaction_id": txn_id or "",
					"masked_phone": "XXXX",
				},
				message="OTP sent successfully. Proceed to verify OTP.",
			)

	replaced, old_sends_left = None, None
	try:
		client = OpenG2PClient()

		open_request = (
			_open_consent_request(lead_id, fayda_id, linked_fayda, linked_farmer) if lead_id else None
		)
		options = None
		cm_open = None
		resent = None
		if open_request:
			frappe.has_permission("A2C Consent Request", "write", doc=open_request.name, throw=True)
			options = _resolve_consent_options(client, kwargs)
			cm_open = _open_cm_request(client, open_request)
			if cm_open and _cancelled_for_wrong_codes(cm_open):
				failed = _fail_consent_for_otp(
					open_request.name, lead_id, "otp_failure_limit_reached", cm_open
				)
				resent = failed, False
			elif cm_open and cm_open["status"] == "pending" and _same_selection(client, cm_open, options):
				resent = _resend_open_request(client, open_request, cm_open, lead_id)
		if resent:
			response, cacheable = resent
			if cacheable:
				_cache_otp_response(idempotency_key, kwargs, response, open_request.name)
			elif idempotency_key:
				frappe.cache().delete_value(f"lock:request_otp:{idempotency_key}")
			return response

		# Resolve the farmer's registry record first, so an unknown Fayda ID fails
		# before a consent request is opened or an OTP is sent.
		#
		# Not for a farmer acting for themselves: the lookup calls the registry's staff
		# search with the caller's own token, which a farmer's sign-in does not carry the
		# staff roles for (it answers 403). The Consent Manager and the beneficiary360 fetch
		# at submit_consent both key on the Fayda ID, so a wrong one is refused there, and
		# the ID itself stands in for the registry record id.
		if not lead_id and _acts_for_self():
			farmer = {"internal_record_id": fayda_id}
		else:
			farmer = client.lookup_beneficiary(fayda_id)

		purpose, selected_scopes, validity_months = options or _resolve_consent_options(client, kwargs)
		otp_kwargs = {}
		if purpose is not None:
			otp_kwargs["purpose"] = purpose
		if selected_scopes is not None:
			otp_kwargs["selected_scopes"] = selected_scopes
		if validity_months is not None:
			otp_kwargs["validity_months"] = validity_months

		if open_request:
			sends_left = _sends_left_at_replacement(open_request, cm_open)
			_refuse_replacement(open_request, cm_open, sends_left)
			if cm_open and cm_open["status"] == "pending":
				# Fail on a selection with nothing to ask for while the old code still works.
				client.otp_grants(
					purpose or client.settings.purpose_code or "loan_origination", selected_scopes
				)
				replaced, old_sends_left = open_request, sends_left
				_cancel_replaced_request(client, open_request)

		# Open the pending consent request.
		#
		# Two links, answering two different questions:
		#
		#   reference_doctype/reference_name  "which lead is THIS consent for?"
		#   A2C Lead.consent_id               "what is this lead's CURRENT consent?"
		#
		# The pointer on the consent request is the relationship and cannot be
		# dropped in favour of the one on the lead: a lead with no open request gets a
		# fresh one (after an approval, say), so the lead's pointer is overwritten. A consent webhook arrives holding a consent
		# request name and has to resolve its lead -- only this direction can still
		# answer that for an earlier, superseded attempt whose delivery is in flight.
		doc = frappe.new_doc("A2C Consent Request")
		doc.farmer = farmer["internal_record_id"]
		doc.farmer_fayda_id = fayda_id
		doc.partner = client.settings.partner_id
		if kwargs.get("consent_type"):
			doc.consent_type = kwargs.get("consent_type")
		if lead_id:
			doc.reference_doctype = "A2C Lead"
			doc.reference_name = lead_id
		doc.status = "Pending OTP"
		doc.otp_last_sent_at = now_datetime()
		doc.insert(ignore_permissions=False)

		# Consent Manager call — raises the OTP consent request; the code goes to the farmer.
		cm_request = client.create_otp_request(fayda_id, **otp_kwargs)

		if lead_id:
			# Denormalised "latest attempt" cache, mirroring A2C Farmer Profile.consent_id.
			# db.set_value deliberately: a consent write must not run (or trip) unrelated
			# Lead validation such as the phone-uniqueness and verification gates.
			frappe.db.set_value("A2C Lead", lead_id, "consent_id", doc.name, update_modified=False)
		elif _acts_for_self():
			from oan_a2c.a2c_marketplace.permissions import get_user_farmer_profile

			# First OTP request for a self-service farmer binds their Fayda ID
			# once the Consent Manager accepts it (so a failed/unknown ID binds nothing).
			bind_fayda_id(fayda_id)
			profile_name = get_user_farmer_profile(frappe.session.user)
			if profile_name:
				frappe.db.set_value(
					"A2C Farmer Profile", profile_name, "consent_id", doc.name, update_modified=False
				)

		if open_request:
			# A new request has the full allowance less the code just sent, so the
			# difference from the old one is what the old one used.
			failures = open_request.otp_failures_carried or 0
			old_failures_left = (cm_open or {}).get("otp_failures_left")
			new_failures_left = cm_request.get("otp_failures_left")
			if old_failures_left is not None and new_failures_left is not None:
				failures += max(0, new_failures_left - old_failures_left)
			sends = open_request.otp_sends_carried or 0
			new_sends_left = cm_request.get("otp_sends_left")
			if sends_left is not None and new_sends_left is not None:
				sends += max(0, new_sends_left + 1 - sends_left)
			doc.otp_failures_carried = failures
			doc.otp_sends_carried = sends
			cm_request = _carry(cm_request, doc)

		# Record what was actually asked for: purpose and scopes are fixed here, not at submit.
		doc.otp_transaction_id = cm_request["id"]
		doc.purpose_id = doc.purpose = (cm_request.get("purpose") or {}).get("code")
		doc.set("requested_data_fields", [])
		for grant in cm_request.get("grants") or []:
			for scope in grant.get("data_scopes") or []:
				doc.append("requested_data_fields", {"field_value": scope, "field_name": scope})
		doc.save(ignore_permissions=False)

		# Only after the new request exists, so a failed one leaves the old one usable.
		if open_request:
			frappe.db.set_value("A2C Consent Request", open_request.name, "status", "Failed")

		res_payload = success_response(
			data={
				"consent_request": doc.name,
				"transaction_id": cm_request["id"],
				"masked_phone": cm_request.get("otp_channel") or "XXXX",
				"otp_expires_at": cm_request.get("otp_expires_at"),
				**otp_counts(cm_request),
			},
			message="OTP sent successfully. Proceed to verify OTP.",
		)

		_cache_otp_response(idempotency_key, kwargs, res_payload, doc.name)

		return res_payload

	except Exception as e:
		if idempotency_key:
			frappe.cache().delete_value(f"lock:request_otp:{idempotency_key}")
		if replaced and old_sends_left is not None:
			# The old request may be cancelled at the Consent Manager, which then no longer
			# reports its sends. Keep the count past the rollback of this failed attempt.
			frappe.db.rollback()
			frappe.db.set_value(
				"A2C Consent Request", replaced.name, "otp_sends_left_at_cancel", str(old_sends_left)
			)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
		raise e


# 4 ───────────────────────────────────────────────────────────────────────────
@route(
	"/v1/consent/otp/verify",
	methods=("POST",),
	summary="Verify OTP and grant consent",
	tier="bank-partner-standard",
)
@validate_request(VerifyOTPSchema)
@handle_api_errors
@api_doc(summary="Verify OTP and grant consent", tags=["Consent Management"])
def verify_otp(**kwargs):
	"""Verify the farmer's OTP; a correct code grants the consent in the Consent
	Manager, so the request becomes Approved. → client.verify_otp"""
	lead_id = kwargs.get("lead_id")
	otp_code = kwargs.get("otp_code")
	consent_request = kwargs.get("consent_request")

	frappe.has_permission("A2C Consent Request", "write", doc=consent_request, throw=True)

	cr_doc = _lock_consent_request(consent_request, "Pending OTP")
	lead_id = _lead_for_consent_request(cr_doc, lead_id)
	if lead_id:
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		assert_can_work_lead()
		_refuse_rejected_lead(lead_id)

	client = OpenG2PClient()
	try:
		consent = client.verify_otp(cr_doc.otp_transaction_id, otp_code)
	except CMRequestError as exc:
		if exc.error_code in ("otp_invalid", "too_many_attempts", "otp_failure_limit_reached"):
			cm_state = {}
			try:
				cm_state = client.get_consent_request(cr_doc.otp_transaction_id)
			except Exception:
				frappe.logger().warning(
					f"Could not fetch consent request state from OpenG2P for {consent_request}"
				)
			cm_state = _carry(cm_state, cr_doc)
			counts = otp_counts(cm_state)
			attempts_left = counts["otp_attempts_left"]
			exhausted = (
				exc.error_code in ("too_many_attempts", "otp_failure_limit_reached")
				or cm_state.get("status") == "cancelled"
				or (attempts_left is not None and attempts_left <= 0)
			)
			if exhausted:
				return _fail_consent_for_otp(consent_request, lead_id, exc.error_code, cm_state)

			frappe.response["http_status_code"] = 400
			if attempts_left == 1:
				message = _("Incorrect code. 1 attempt left.")
			elif attempts_left is not None:
				message = _("Incorrect code. {0} attempts left.").format(attempts_left)
			else:
				message = _("Incorrect code. Please try again.")
			return error_response(
				message=message,
				code="OTP_INVALID",
				details={
					"error_code": exc.error_code,
					**counts,
					"consent_request_status": cr_doc.status,
					"lead_rejected": False,
				},
			)
		if exc.details:
			exc.details = otp_counts(_carry(exc.details, cr_doc))
		raise

	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Info",
			"reference_doctype": "A2C Consent Request",
			"reference_name": consent_request,
			"content": f"OpenG2P Verify OTP Data: {frappe.as_json(consent)}",
		}
	).insert(ignore_permissions=True)

	# The consent is granted upstream, so it is Approved here too. The farmer data
	# is fetched against it in submit_consent, which records data_fetched_at.
	frappe.db.set_value(
		"A2C Consent Request",
		consent_request,
		{
			"status": "Approved",
			"otp_verified_at": now_datetime(),
			"openg2p_consent_id": consent["consent_id"],
			"validity_from": (consent.get("valid_from") or "")[:10] or None,
			"validity_to": (consent.get("valid_until") or "")[:10] or None,
		},
	)

	return success_response(
		data={
			"lead_id": lead_id,
			"consent_request": consent_request,
			"transaction_id": cr_doc.otp_transaction_id,
			"openg2p_consent_id": consent["consent_id"],
			"status": "Approved",
			"validity_from": (consent.get("valid_from") or "")[:10] or None,
			"validity_to": (consent.get("valid_until") or "")[:10] or None,
		},
		message="Consent approved. Proceed to fetch the farmer's data.",
	)


# 4b ──────────────────────────────────────────────────────────────────────────
@route(
	"/v1/consent/otp/resend", methods=("POST",), summary="Resend consent OTP", tier="bank-partner-standard"
)
@validate_request(ResendOTPSchema)
@handle_api_errors
@api_doc(summary="Resend consent OTP", tags=["Consent Management"])
@rate_limit_per_user(limit=5, window=60)
def resend_otp(**kwargs):
	"""Send the farmer a new OTP; the previous code stops working. → client.resend_otp"""
	consent_request = kwargs.get("consent_request")

	frappe.has_permission("A2C Consent Request", "write", doc=consent_request, throw=True)
	cr_doc = _lock_consent_request(consent_request, "Pending OTP")
	lead_id = _lead_for_consent_request(cr_doc, kwargs.get("lead_id"))
	if lead_id:
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		assert_can_work_lead()
		_refuse_rejected_lead(lead_id)

	client = OpenG2PClient()
	try:
		if cr_doc.otp_sends_carried:
			cm_state = client.get_consent_request(cr_doc.otp_transaction_id)
			if cm_state["status"] == "pending" and _carry(cm_state, cr_doc).get("otp_sends_left") == 0:
				raise _refused("resend_limit_reached", otp_counts(cm_state))
		cm_request = client.resend_otp(cr_doc.otp_transaction_id)
	except CMRequestError as exc:
		if exc.details:
			exc.details = otp_counts(_carry(exc.details, cr_doc))
		raise
	frappe.db.set_value("A2C Consent Request", consent_request, "otp_last_sent_at", now_datetime())
	return success_response(
		data={
			"consent_request": consent_request,
			"transaction_id": cr_doc.otp_transaction_id,
			"masked_phone": cm_request.get("otp_channel") or "XXXX",
			"otp_expires_at": cm_request.get("otp_expires_at"),
			**otp_counts(_carry(cm_request, cr_doc)),
		},
		message="OTP resent successfully.",
	)


_EVIDENCE_TYPES = (
	((".pdf",), b"%PDF-", "application/pdf"),
	((".jpg", ".jpeg"), b"\xff\xd8\xff", "image/jpeg"),
	((".png",), b"\x89PNG\r\n\x1a\n", "image/png"),
)


def _decode_evidence(filename: str, content_base64: str) -> tuple[bytes, str]:
	b64_data = content_base64.split(",", 1)[1] if "," in content_base64 else content_base64
	b64_data = b64_data.replace("-", "+").replace("_", "/")
	b64_data += "=" * (-len(b64_data) % 4)
	try:
		file_content = base64.b64decode(b64_data, validate=True)
	except binascii.Error, ValueError:
		frappe.throw(_("Invalid base64 content."), frappe.ValidationError)

	if len(file_content) > 10 * 1024 * 1024:
		frappe.throw(_("Evidence file exceeds the 10 MB maximum size."), frappe.ValidationError)

	lower_name = str(filename).lower()
	for extensions, magic, content_type in _EVIDENCE_TYPES:
		if lower_name.endswith(extensions) and file_content.startswith(magic):
			return file_content, content_type

	frappe.throw(_("Evidence file must be a PDF, JPEG, or PNG."), frappe.ValidationError)


# 4b ──────────────────────────────────────────────────────────────────────────
@validate_request(UploadEvidenceSchema)
@handle_api_errors
@api_doc(summary="Upload signed consent evidence", tags=["Consent Management"])
@rate_limit_per_user(limit=5, window=60)
def upload_evidence(**kwargs):
	"""Attach the signed form (PDF, JPEG or PNG) to the pending consent request as evidence
	at the Consent Manager. → client.upload_evidence"""
	consent_request = kwargs["consent_request"]
	frappe.has_permission("A2C Consent Request", "write", doc=consent_request, throw=True)
	cr_doc = _lock_consent_request(consent_request, "Pending OTP")
	lead_id = _lead_for_consent_request(cr_doc, kwargs.get("lead_id"))
	if lead_id:
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		assert_can_work_lead()
		_refuse_rejected_lead(lead_id)

	file_content, content_type = _decode_evidence(kwargs["filename"], kwargs["content_base64"])
	evidence = OpenG2PClient().upload_evidence(
		cr_doc.otp_transaction_id,
		kwargs["filename"],
		file_content,
		content_type,
		kwargs["kind"],
	)
	return success_response(data=evidence, message="Evidence uploaded.")


# 5 ───────────────────────────────────────────────────────────────────────────
@validate_request(SubmitConsentSchema)
@handle_api_errors
@api_doc(summary="Fetch farmer data under approved consent", tags=["Consent Management"])
def submit_consent(**kwargs):
	"""Fetch the farmer's registry data against the approved consent and save it to
	the lead / farmer profile. → client.fetch_farmer_profile"""
	lead_id = kwargs.get("lead_id")
	consent_request = kwargs.get("consent_request")
	consent_form_filename = kwargs.get("consent_form_filename")
	consent_form_base64 = kwargs.get("consent_form_base64")

	frappe.has_permission("A2C Consent Request", "write", doc=consent_request, throw=True)

	# 1. Idempotency Check (Pessimistic lock row first to check state safely)
	row = frappe.db.get_value(
		"A2C Consent Request", consent_request, ["name", "data_fetched_at"], for_update=True
	)
	if not row:
		frappe.throw(
			_("A2C Consent Request '{0}' not found.").format(consent_request), frappe.DoesNotExistError
		)

	# The lead comes from the consent request, not from the caller -- see
	# _lead_for_consent_request. Resolved before any branch so both the replay path
	# and the live path are checked identically.
	lead_id = _lead_for_consent_request(frappe.get_doc("A2C Consent Request", consent_request), lead_id)
	if lead_id:
		frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
		assert_can_work_lead()
		# Also on the replay path: its response carries the farmer's name.
		_refuse_rejected_lead(lead_id)

	if row[1]:
		cr_doc = frappe.get_doc("A2C Consent Request", consent_request)
		return success_response(
			data={
				"lead_id": lead_id,
				"consent_request": cr_doc.name,
				"status": cr_doc.status,
				"openg2p_consent_id": cr_doc.openg2p_consent_id,
				"consent_receipt": cr_doc.consent_receipt,
				"data_fetched_at": cr_doc.data_fetched_at,
				"farmer_preview": _get_farmer_preview_from_lead(lead_id) if lead_id else {},
			},
			message="Farmer data was already fetched under this consent.",
		)

	# 2. Retrieve the locked, approved request
	cr_doc = _lock_consent_request(consent_request, "Approved")
	if not cr_doc.openg2p_consent_id:
		frappe.throw(_("Consent request '{0}' has no granted consent.").format(consent_request))

	# Define savepoint for rollback of partial writes on failure
	frappe.db.savepoint("before_submit")

	try:
		if consent_form_base64:
			if not consent_form_filename:
				frappe.throw(_("consent_form_filename is required with consent_form_base64."))
			b64_data = (
				consent_form_base64.split(",", 1)[1] if "," in consent_form_base64 else consent_form_base64
			)
			# Add padding and use urlsafe variant to accept both standard and URL-safe base64
			b64_data += "=" * (-len(b64_data) % 4)
			file_content = base64.urlsafe_b64decode(b64_data)

			# Consent form must be a PDF, max 10 MB. Check the decoded bytes: the size
			# on the real content (not the base64 length), and the %PDF- magic header so
			# a mislabeled/renamed non-PDF is rejected regardless of filename extension.
			if len(file_content) > 10 * 1024 * 1024:
				frappe.throw(_("Consent form exceeds the 10 MB maximum size."), frappe.ValidationError)
			if not (str(consent_form_filename).lower().endswith(".pdf") and file_content[:5] == b"%PDF-"):
				frappe.throw(_("Consent form must be a PDF file."), frappe.ValidationError)

			# Build the File doc directly with ignore_permissions rather than save_file():
			# save_file dedupes by content hash, so an identical consent PDF saved by another
			# user leaves a private File that validate_private_file_access blocks this caller
			# from re-attaching. This is a trusted server-side write, so bypass that check.
			#
			# Attach to the lead when there is one, otherwise to the consent request
			# itself. NOT to A2C Farmer Profile keyed on `cr_doc.farmer`: that field
			# holds the registry record id, not a Farmer Profile name.
			file_doc = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": consent_form_filename,
					"content": file_content,
					"attached_to_doctype": "A2C Lead" if lead_id else "A2C Consent Request",
					"attached_to_name": lead_id or cr_doc.name,
					"is_private": 1,
				}
			)
			file_doc.insert(ignore_permissions=True)
			cr_doc.consent_form_attachment = file_doc.file_url

		if kwargs.get("consent_type") and not cr_doc.consent_type:
			cr_doc.consent_type = kwargs.get("consent_type")
		cr_doc.save(ignore_permissions=False)

		# Composite call — the farmer's registry data under the granted consent.
		record = OpenG2PClient().fetch_farmer_profile(cr_doc.farmer_fayda_id, cr_doc.openg2p_consent_id)
		profile_fields = extract_profile_fields(record)
		full_name = f"{profile_fields['first_name']} {profile_fields.get('last_name', '')}".strip()

		data_fetched_at = now_datetime()
		frappe.db.set_value("A2C Consent Request", consent_request, "data_fetched_at", data_fetched_at)

		# Route the data through the same queued path the consent webhook uses, so
		# process_consent_data stays the single writer of A2C Farmer Profile.
		# validate_and_enqueue_consent looks the request up by consent.id ==
		# openg2p_consent_id. enforce_permission=False: called in-process, not via
		# authenticated HTTP. enqueue_after_commit: process_consent_data must run in
		# its own transaction only after this one commits, so it sees the committed
		# status and its rollback/commit can never corrupt this request.
		consent_payload = {
			"source": "agri_composite",
			"event_type": "WEBSUB_INDIVIDUAL_UPDATED",
			"published_at": to_tz_aware_iso(now_datetime()),
			"consent": {
				"id": cr_doc.openg2p_consent_id,
				"consent_creation_request_id": cr_doc.otp_transaction_id,
				"status": "approved",
				"approved_at": to_tz_aware_iso(now_datetime()),
			},
			# The registry record id the request was opened against in request_otp.
			"farmer": {"id": cr_doc.farmer, "name": full_name},
			"selected_data": record,
		}
		validate_and_enqueue_consent(consent_payload, enforce_permission=False, enqueue_after_commit=True)

		# Generate and store the signed consent receipt.
		receipt = generate_consent_receipt(consent_request)
		if receipt:
			frappe.db.set_value(
				"A2C Consent Request", consent_request, "consent_receipt", receipt.get("signature")
			)

		# Sync the lead's headline fields from the registry record.
		farmer_preview = {}
		if lead_id:
			mobile = profile_fields.get("phone_number") or ""
			farmer_preview = {
				"given_name": profile_fields["first_name"].title(),
				"family_name": " ".join(p.title() for p in profile_fields.get("last_name", "").split()),
				"email": "",
				"phone_no": [mobile] if mobile else [],
			}
			try:
				lead = frappe.get_doc("A2C Lead", lead_id)
				lead.first_name = farmer_preview["given_name"]
				if farmer_preview["family_name"]:
					lead.last_name = farmer_preview["family_name"]
				if mobile and not lead.phone_number:
					lead.phone_number = mobile
				# The agent reads the lead but holds no write on it, so the system saves it; the
				# read check at the top of this endpoint is the access control.
				lead.flags.ignore_permissions = True
				lead.save()
			except Exception as e:
				frappe.logger().warning(f"Could not save farmer fields to lead {lead_id}: {e}")

			# Approved consent with the farmer's data fetched: the lead is verified.
			verify_lead_on_consent(lead_id)

	except Exception as e:
		# The consent stays granted upstream and the request stays Approved with no
		# data_fetched_at, so calling submit_consent again simply re-fetches the data.
		frappe.db.rollback(save_point="before_submit")
		frappe.log_error(frappe.get_traceback(), f"Consent submission failed: {e!s}", defer_insert=True)
		raise e

	return success_response(
		data={
			"lead_id": lead_id,
			"consent_request": consent_request,
			"status": "Approved",
			"openg2p_consent_id": cr_doc.openg2p_consent_id,
			"consent_receipt": receipt.get("signature") if receipt else None,
			"data_fetched_at": data_fetched_at,
			"farmer_preview": farmer_preview,
		},
		message="Farmer data fetched under the approved consent.",
	)


# 6 ───────────────────────────────────────────────────────────────────────────
@route("/v1/consent/reasons", methods=("GET",), summary="List consent reasons", tier="bank-partner-standard")
@handle_api_errors
@api_doc(summary="List consent reasons", tags=["Consent Management"])
def get_consent_reasons():
	"""Purposes the partner may raise consent for. → Consent Manager bindings"""
	purposes = list(dict.fromkeys(p for b in OpenG2PClient().get_bindings() for p in b["allowed_purposes"]))
	return success_response(
		data=[{"id": i, "name": code, "description": None} for i, code in enumerate(purposes, start=1)],
		message="Consent reasons retrieved successfully.",
	)


# 7 ───────────────────────────────────────────────────────────────────────────
@route(
	"/v1/consent/allowed-fields",
	methods=("GET",),
	summary="List allowed consent data fields",
	tier="bank-partner-standard",
)
@validate_request(GetConsentAllowedFieldsSchema)
@handle_api_errors
@api_doc(summary="List allowed consent data fields", tags=["Consent Management"])
def get_consent_allowed_fields(**kwargs):
	"""Data scopes the partner may request, per data controller. → Consent Manager bindings"""
	scopes = [
		(
			b["data_controller"],
			s,
			b.get("allowed_purposes") or [],
			b.get("max_validity_duration"),
		)
		for b in OpenG2PClient().get_bindings()
		for s in b["allowed_data_scopes"]
	]
	return success_response(
		data=[
			{
				"id": i,
				"name": scope,
				"data_controller": controller,
				"allowed_purposes": allowed_purposes,
				"max_validity_duration": max_validity_duration,
			}
			for i, (controller, scope, allowed_purposes, max_validity_duration) in enumerate(scopes, start=1)
		],
		message="Allowed data fields retrieved successfully.",
	)


# ─── Consent request resource ─────────────────────────────────────────────────
# These routes follow the Consent Manager's own path for a consent request:
#
#   POST /v1/consent/requests                      → POST /consent-requests
#   POST /v1/consent/requests/{id}/verify-otp      → POST /consent-requests/{id}/verify-otp
#   POST /v1/consent/requests/{id}/resend-otp      → POST /consent-requests/{id}/resend-otp
#   POST /v1/consent/requests/{id}/farmer-data     → composite farmer-profile query
#   POST /v1/consent/requests/{id}/evidence        → POST /consent-requests/{id}/evidence
#   GET  /v1/consent/requests/{id}
#
# The older /v1/consent/otp* routes stay as they are and run the same functions.


def _from_path(kwargs):
	"""The path's consent request id, which a body field must not override."""
	kwargs["consent_request"] = kwargs.pop("consentRequestId", None) or kwargs.get("consent_request")
	return kwargs


@route(
	"/v1/consent/requests",
	methods=("POST",),
	summary="Open a consent request and send OTP",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Open a consent request and send OTP", tags=["Consent Management"])
def create_consent_request(**kwargs):
	"""Open a consent request; the Consent Manager sends the farmer an OTP.

	Before the restructure this route submitted an already-verified request, with
	`consent_request` in the body and no `fayda_id`. That body still gets the old
	behaviour, so clients built against it keep working.
	"""
	if kwargs.get("consent_request") and not kwargs.get("fayda_id"):
		return submit_consent(**kwargs)
	return request_otp(**kwargs)


@route(
	"/v1/consent/requests/<consentRequestId>/verify-otp",
	methods=("POST",),
	summary="Verify consent OTP",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Verify consent OTP", tags=["Consent Management"])
def verify_consent_otp(**kwargs):
	return verify_otp(**_from_path(kwargs))


@route(
	"/v1/consent/requests/<consentRequestId>/resend-otp",
	methods=("POST",),
	summary="Resend consent OTP",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Resend consent OTP", tags=["Consent Management"])
def resend_consent_otp(**kwargs):
	return resend_otp(**_from_path(kwargs))


@route(
	"/v1/consent/requests/<consentRequestId>/evidence",
	methods=("POST",),
	summary="Upload consent evidence",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Upload consent evidence", tags=["Consent Management"])
def upload_consent_evidence(**kwargs):
	return upload_evidence(**_from_path(kwargs))


@route(
	"/v1/consent/requests/<consentRequestId>/farmer-data",
	methods=("POST",),
	summary="Fetch farmer data for an approved consent",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Fetch farmer data for an approved consent", tags=["Consent Management"])
def fetch_consent_farmer_data(**kwargs):
	return submit_consent(**_from_path(kwargs))


@route(
	"/v1/consent/requests/<consentRequestId>",
	methods=("GET",),
	summary="Get consent request state",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Get consent request state", tags=["Consent Management"])
def get_consent_request(**kwargs):
	"""The consent request's state, so a client can resume the flow at the right step."""
	consent_request = _from_path(kwargs)["consent_request"]
	frappe.has_permission("A2C Consent Request", "read", doc=consent_request, throw=True)
	cr_doc = frappe.get_doc("A2C Consent Request", consent_request)

	if cr_doc.status == "Pending OTP":
		next_step = "verify_otp"
	elif cr_doc.status == "Approved" and not cr_doc.data_fetched_at:
		next_step = "fetch_farmer_data"
	else:
		next_step = None

	return success_response(
		data={
			"consent_request": cr_doc.name,
			"status": cr_doc.status,
			"next_step": next_step,
			"lead_id": _lead_for_consent_request(cr_doc),
			"purpose": cr_doc.purpose,
			"data_scopes": [row.field_value for row in cr_doc.requested_data_fields],
			"openg2p_consent_id": cr_doc.openg2p_consent_id,
			"validity_from": cr_doc.validity_from,
			"validity_to": cr_doc.validity_to,
			"otp_verified_at": cr_doc.otp_verified_at,
			"data_fetched_at": cr_doc.data_fetched_at,
			"consent_receipt": cr_doc.consent_receipt,
		},
		message="Consent request retrieved successfully.",
	)
