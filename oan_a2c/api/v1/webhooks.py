import frappe
from frappe import _
from frappe.utils import sanitize_html
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import api_doc, handle_api_errors, success_response, validate_phone_string

from oan_a2c.a2c_marketplace.lead_status import LOCKED_STATUSES
from oan_a2c.api.utils import notify_lead_event

route = prefixed("/api")


def _combine_phone_and_country_code(phone_number: str, country_code: str | None) -> str:
	"""Combine a local/national phone_number with country_code into E.164 if needed.

	Supports ISO 3166-1 alpha-2 codes (e.g. "ET") and numeric calling codes
	(e.g. "+251", "251", "00251"). If phone_number is already E.164 (starts with
	"+") or country_code is omitted, phone_number is returned as-is for
	validate_phone_string().
	"""
	raw_phone = str(phone_number).strip()
	if not country_code or not str(country_code).strip() or raw_phone.startswith("+"):
		return raw_phone

	import phonenumbers

	cc = str(country_code).strip()
	if cc.isalpha() and len(cc) == 2:
		region = cc.upper()
		if phonenumbers.country_code_for_region(region) == 0:
			frappe.throw(_("Invalid country_code: {0}").format(country_code), frappe.ValidationError)
	else:
		digits = cc[2:] if cc.startswith("00") else cc.lstrip("+")
		if not digits.isdigit():
			frappe.throw(_("Invalid country_code: {0}").format(country_code), frappe.ValidationError)
		region = phonenumbers.region_code_for_country_code(int(digits))
		if region == "ZZ":
			frappe.throw(_("Invalid country_code: {0}").format(country_code), frappe.ValidationError)

	try:
		parsed = phonenumbers.parse(raw_phone, region)
	except phonenumbers.NumberParseException as e:
		frappe.throw(_(str(e)), frappe.ValidationError)

	return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


@route("/v1/webhooks/leads", methods=("POST",), auth="api_key", summary="Receive a lead referral")
@handle_api_errors
@api_doc(summary="Receive a lead referral", tags=["Inbound Webhooks"])
def lead_inbound(
	phone_number: str | None = None,
	country_code: str | None = None,
	lead_source: str = "Missed Call",
	external_ref_id: str | None = None,
	timestamp: str | None = None,
):
	"""
	Automated lead intake from external telco systems (IVR / missed call gateways).

	Authentication: two hops, neither of them JWT.

	The partner authenticates to the APISIX gateway with a `key-auth` credential.
	The gateway then rewrites the Authorization header to a Frappe API key/secret for a dedicated
	service user (`Authorization: token <key>:<secret>`), which Frappe validates
	in validate_auth_via_api_keys() before auth_hooks run. The route is declared
	an API-key path to oan_auth_service's middleware, which refuses any other
	credential, so frappe.session.user is the service user by the time we get here.

	The route is deliberately *not* registered as a guest route: without that
	credential the request is rejected before reaching this function, so a caller
	who bypasses the gateway and hits the origin directly gets a 401 rather than a lead.

	Idempotency contract (spec §4.4):
	  - Primary Check: By External Reference ID. If a lead already exists with this
	    external reference, we idempotently update it and return success.
	  - Secondary Check: By Phone Number (within active funnel: Open, Initiated).
	    If an active lead exists, we update it rather than duplicating.
	  - Else: Create a fresh lead mapping phone_number and external_id.
	"""
	# Telco webhook is a guest/machine-to-machine endpoint.
	# Lead creation and updates run with ignore_permissions=True.
	if not phone_number or not str(phone_number).strip():
		frappe.throw(_("phone_number is required"), frappe.MandatoryError)

	phone_number = str(phone_number).strip()

	# Only validate/normalize to E.164 when country_code is passed separately.
	# Without country_code, phone_number is accepted without requiring a country code.
	if country_code is not None and str(country_code).strip() != "":
		phone_number = _combine_phone_and_country_code(phone_number, country_code)
		try:
			phone_number = validate_phone_string(phone_number)
		except ValueError as e:
			frappe.throw(_(str(e)), frappe.ValidationError)

	# Validate and sanitize lead_source against permitted Select choices
	allowed_sources = ("Missed Call", "IVR", "SMS", "Agent Entry")
	if lead_source not in allowed_sources:
		lead_source = "Missed Call"

	# 1. Primary Deduplication Check: By External Reference ID
	if external_ref_id:
		existing_by_ref = frappe.db.get_value("A2C Lead", {"external_id": external_ref_id}, "name")
		if existing_by_ref:
			return _update_existing_lead(existing_by_ref, lead_source, external_ref_id, timestamp)

	# 2. Secondary Deduplication Check: By Phone Number (a lead still open)
	existing_by_phone = frappe.db.get_value(
		"A2C Lead",
		{"phone_number": phone_number, "status": ("not in", LOCKED_STATUSES)},
		"name",
	)
	if existing_by_phone:
		return _update_existing_lead(existing_by_phone, lead_source, external_ref_id, timestamp)

	# 3. No match found — create a fresh lead
	new_lead = frappe.new_doc("A2C Lead")
	new_lead.phone_number = phone_number
	new_lead.external_id = external_ref_id
	new_lead.lead_source = lead_source
	new_lead.status = "Active"
	new_lead.call_notes = _build_event_note(lead_source, external_ref_id, timestamp)
	new_lead.insert(ignore_permissions=True)

	notify_lead_event(
		new_lead.name,
		subject=_("New inbound lead captured ({0})").format(lead_source),
	)

	return success_response(data={"lead_id": new_lead.name}, message="Lead captured successfully.")


def _update_existing_lead(lead_name, lead_source, external_ref_id, timestamp):
	"""Idempotently updates an existing lead's audit/call logs to prevent duplicate entries."""
	existing_doc = frappe.get_doc("A2C Lead", lead_name)

	event_note = _build_event_note(lead_source, external_ref_id, timestamp)
	if existing_doc.call_notes:
		existing_doc.call_notes = existing_doc.call_notes + "\n\n" + event_note
	else:
		existing_doc.call_notes = event_note

	# If the lead did not have an external_id set, populate it now
	if external_ref_id and not existing_doc.external_id:
		existing_doc.external_id = external_ref_id

	existing_doc.save(ignore_permissions=True)

	notify_lead_event(
		lead_name,
		subject=_("New inbound event on lead ({0})").format(lead_source),
	)

	return success_response(
		data={"lead_id": lead_name}, message="Existing active lead updated with new event."
	)


def _build_event_note(lead_source, external_ref_id, timestamp):
	"""Formats a single inbound event into a human-readable audit line.

	Note format is a contract parsed back by get_lead_call_logs in leads.py:
	"Source: ... | Ref ID: ... | Received: ... | Timestamp: ...". Keep the
	"Key: value" shape and the " | " separators intact.

	"Received" is the server-side receive time and is ALWAYS present, so every
	event has a trustworthy timestamp. "Timestamp" is the caller-reported time
	(from the external telco/IVR system) and is optional / untrusted.
	"""
	if external_ref_id:
		external_ref_id = sanitize_html(external_ref_id)
	if timestamp:
		timestamp = sanitize_html(timestamp)

	parts = [f"Source: {lead_source}"]
	if external_ref_id:
		parts.append(f"Ref ID: {external_ref_id}")
	# Server-generated receive time — reliable, always recorded.
	parts.append(f"Received: {frappe.utils.now()}")
	if timestamp:
		parts.append(f"Timestamp: {timestamp}")
	return " | ".join(parts)
