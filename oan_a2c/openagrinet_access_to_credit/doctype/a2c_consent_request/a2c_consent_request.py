import json

import frappe
from frappe.model.document import Document
from frappe.utils import getdate, today

# Filters for a consent the farmer's data was fetched under. A consent is Approved
# when the Consent Manager grants it (OTP verified); the registry data is fetched
# as a separate step. Anything that needs the farmer's data gates on both.
# Note: `["!=", None]` rather than `["is", "set"]` because Frappe's `is set` compiles
# to `<> ''` on Datetime columns, which Postgres rejects (`invalid input syntax for type timestamp: ""`).
CONSENT_WITH_DATA = {"status": "Approved", "data_fetched_at": ["!=", None]}


def has_farmer_data(consent_request) -> bool:
	"""True when `consent_request` is approved and the farmer's data was fetched under it."""
	return bool(
		consent_request
		and frappe.db.exists("A2C Consent Request", {"name": consent_request, **CONSENT_WITH_DATA})
	)


def get_registry_data(consent_request):
	"""The farmer's registry record fetched under `consent_request`, as parsed JSON; None if none.

	The consent request owns it: it is what the farmer consented to share, and a farmer's
	later consent leaves the earlier one's data as it was.
	"""
	if not consent_request:
		return None
	raw = frappe.db.get_value("A2C Consent Request", consent_request, "raw_consent_data")
	if isinstance(raw, str):
		try:
			raw = json.loads(raw)
		except ValueError:
			pass
	return raw or None


def get_profile_data_consent(profile):
	"""The farmer's newest consent request that delivered data, matched by Fayda ID or
	Farmer ID; None if none.

	A profile keeps no pointer to it: a later consent still pending leaves the earlier
	one's data as the profile's until the new one delivers.
	"""
	from oan_a2c.a2c_marketplace.farmer_identity import is_farmer_id, is_profile_id, normalize_fayda_id

	ids = frappe.db.get_value("A2C Farmer Profile", profile, ["fayda_id", "farmer_id"]) if profile else None
	if not ids:
		return None
	fayda_id, farmer_id = ids
	needles = [normalize_fayda_id(fayda_id)]
	if is_farmer_id(farmer_id):
		needles.append(normalize_fayda_id(farmer_id))
	needles = [needle for needle in needles if needle]
	if not needles:
		return None
	for row in frappe.get_all(
		"A2C Consent Request",
		filters=CONSENT_WITH_DATA,
		or_filters=[["farmer_fayda_id", "like", f"%{needle}%"] for needle in needles],
		fields=["name", "farmer_fayda_id"],
		order_by="data_fetched_at desc",
	):
		if is_profile_id(row.farmer_fayda_id, fayda_id, farmer_id):
			return row.name
	return None


def get_lead_consent(lead_id):
	"""The lead's latest consent attempt, approved or not; None if it has none."""
	return frappe.db.get_value("A2C Lead", lead_id, "consent_id") or frappe.db.get_value(
		"A2C Consent Request",
		{"reference_doctype": "A2C Lead", "reference_name": lead_id},
		"name",
		order_by="creation desc",
	)


def get_lead_data_consent(lead_id):
	"""The newest consent raised for this lead that delivered data; None if none.

	Never matched by Fayda ID: a consent given for one lead does not open the farmer's
	data on another. A later attempt still pending leaves the earlier data in place.
	"""
	consent = frappe.db.get_value(
		"A2C Consent Request",
		{**CONSENT_WITH_DATA, "reference_doctype": "A2C Lead", "reference_name": lead_id},
		"name",
		order_by="data_fetched_at desc",
	)
	if consent:
		return consent
	current = frappe.db.get_value("A2C Lead", lead_id, "consent_id")
	return current if has_farmer_data(current) else None


def get_lead_unexpired_data_consent(lead_id):
	"""The newest consent for this lead that delivered data and has not expired; None if none.

	A revoked or rejected consent is no longer Approved, so it is not matched.
	"""
	rows = frappe.get_all(
		"A2C Consent Request",
		filters=CONSENT_WITH_DATA,
		or_filters=[
			["reference_name", "=", lead_id],
			["name", "=", frappe.db.get_value("A2C Lead", lead_id, "consent_id") or ""],
		],
		fields=["name", "reference_doctype", "reference_name", "validity_to"],
		order_by="data_fetched_at desc",
	)
	for row in rows:
		if row.reference_name == lead_id and row.reference_doctype != "A2C Lead":
			continue
		if not row.validity_to or getdate(row.validity_to) >= getdate(today()):
			return row.name
	return None


def get_application_registry_data(application):
	"""The registry record behind a loan application: that of its own consent, and only when
	it names none that of a consent raised for its lead."""
	consent = application.get("consent_id")
	if not consent and application.get("lead_id"):
		consent = get_lead_data_consent(application.get("lead_id"))
	return get_registry_data(consent)


class A2CConsentRequest(Document):
	pass
