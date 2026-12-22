import frappe
from frappe import _
from frappe.utils import sanitize_html
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	api_doc,
	assemble_phone_number,
	handle_api_errors,
	require_permission,
	success_response,
	validate_phone_string,
)

from oan_a2c.a2c_marketplace.lead_status import locked_statuses
from oan_a2c.a2c_marketplace.lead_workflow import notify_lead_event
from oan_a2c.a2c_marketplace.voice_note import VoiceNote, attach_voice_note, read_voice_note

route = prefixed("/api")


@route(
	"/v1/webhooks/leads",
	methods=("POST",),
	auth="api_key",
	summary="Receive a lead referral",
	request_types=("application/json", "multipart/form-data"),
)
@handle_api_errors
@api_doc(summary="Receive a lead referral", tags=["Inbound Webhooks"])
@require_permission("A2C Lead", "create")
@require_permission("A2C Lead", "write")
def lead_inbound(
	phone_number: str | None = None,
	country_code: str | None = None,
	source: str = "Missed Call",
	external_id: str | None = None,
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

	The caller names the lead (`external_id`, its id in leads-api) and the channel
	(`source`: IVR or Missed Call). An IVR call may bring the caller's voice note: send
	multipart/form-data with the fields and one MP3 or WAV file (up to 10 MB). It is
	stored privately on the lead and linked from that call's line in the call history.

	Idempotency contract (spec §4.4):
	  - Primary Check: By External Reference ID. If a lead already exists with this
	    external reference, we idempotently update it and return success.
	  - Secondary Check: By Phone Number (within active funnel: Open, Initiated).
	    If an active lead exists, we update it rather than duplicating.
	  - Else: Create a fresh lead mapping phone_number and external_id.
	"""
	if not phone_number or not str(phone_number).strip():
		frappe.throw(_("phone_number is required"), frappe.MandatoryError)

	phone_number = str(phone_number).strip()

	# Checked before anything is recorded, so a bad file refuses the call.
	voice_note = read_voice_note()

	# Only validate/normalize to E.164 when country_code is passed separately.
	# Without country_code, phone_number is accepted without requiring a country code.
	if country_code is not None and str(country_code).strip() != "":
		# Joined onto the country code unless already international; validate_phone_string
		# then normalises to E.164 (it also drops a national leading zero).
		if not phone_number.startswith("+"):
			phone_number = assemble_phone_number(phone_number, country_code=country_code)
		try:
			phone_number = validate_phone_string(phone_number)
		except ValueError as e:
			frappe.throw(_(str(e)), frappe.ValidationError)

	# Validate and sanitize source against permitted Select choices
	allowed_sources = ("Missed Call", "IVR", "SMS", "Agent Entry")
	if source not in allowed_sources:
		source = "Missed Call"

	# 1. Primary Deduplication Check: By External Reference ID
	if external_id:
		existing_by_ref = frappe.db.get_value("A2C Lead", {"external_id": external_id}, "name")
		if existing_by_ref:
			return _update_existing_lead(existing_by_ref, source, external_id, timestamp, voice_note)

	# 2. Secondary Deduplication Check: By Phone Number (a lead still open)
	existing_by_phone = frappe.db.get_value(
		"A2C Lead",
		{"phone_number": phone_number, "status": ("not in", locked_statuses())},
		"name",
	)
	if existing_by_phone:
		return _update_existing_lead(existing_by_phone, source, external_id, timestamp, voice_note)

	# 3. No match found — create a fresh lead
	new_lead = frappe.new_doc("A2C Lead")
	new_lead.phone_number = phone_number
	new_lead.external_id = external_id
	new_lead.lead_source = source
	new_lead.status = "Active"
	new_lead.insert()
	_record_event(new_lead, source, external_id, timestamp, voice_note)
	new_lead.save()

	notify_lead_event(
		new_lead.name,
		subject=_("New inbound lead captured ({0})").format(source),
	)

	return success_response(data={"lead_id": new_lead.name}, message="Lead captured successfully.")


def _record_event(lead_doc, source, external_id, timestamp, voice_note: VoiceNote | None):
	"""Add this call to the lead's call history, with its voice note stored on the lead."""
	voice_note_url = attach_voice_note(lead_doc.name, voice_note) if voice_note else None
	event_note = _build_event_note(source, external_id, timestamp, voice_note_url)
	if lead_doc.call_notes:
		lead_doc.call_notes = lead_doc.call_notes + "\n\n" + event_note
	else:
		lead_doc.call_notes = event_note


def _update_existing_lead(lead_name, source, external_id, timestamp, voice_note=None):
	"""Idempotently updates an existing lead's audit/call logs to prevent duplicate entries."""
	existing_doc = frappe.get_doc("A2C Lead", lead_name)

	_record_event(existing_doc, source, external_id, timestamp, voice_note)

	# If the lead did not have an external_id set, populate it now
	if external_id and not existing_doc.external_id:
		existing_doc.external_id = external_id

	existing_doc.save()

	notify_lead_event(
		lead_name,
		subject=_("New inbound event on lead ({0})").format(source),
	)

	return success_response(
		data={"lead_id": lead_name}, message="Existing active lead updated with new event."
	)


def _build_event_note(source, external_id, timestamp, voice_note_url=None):
	"""Formats a single inbound event into a human-readable audit line.

	Note format is a contract parsed back by get_lead_call_logs in leads.py:
	"Source: ... | Ref ID: ... | Received: ... | Timestamp: ... | Voice Note: <file url>". Keep the
	"Key: value" shape and the " | " separators intact.

	"Received" is the server-side receive time and is ALWAYS present, so every
	event has a trustworthy timestamp. "Timestamp" is the caller-reported time
	(from the external telco/IVR system) and is optional / untrusted.
	"""
	if external_id:
		external_id = sanitize_html(external_id)
	if timestamp:
		timestamp = sanitize_html(timestamp)

	parts = [f"Source: {source}"]
	if external_id:
		parts.append(f"Ref ID: {external_id}")
	# Server-generated receive time — reliable, always recorded.
	parts.append(f"Received: {frappe.utils.now()}")
	if timestamp:
		parts.append(f"Timestamp: {timestamp}")
	if voice_note_url:
		parts.append(f"Voice Note: {voice_note_url}")
	return " | ".join(parts)
