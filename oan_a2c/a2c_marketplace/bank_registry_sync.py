"""Keep the banks of the Participant Registry's Organisation register in A2C.

The registry owns the bank: its legal name, TIN (A2C's `bank_code`), `partner_id`, brand name,
website, logo, registered address, work email and phone, GRO and ops contacts, and the KYC
document. A2C copies them from the registry's full record and refuses its own edits of them
(`is_registry_managed`). A2C keeps only what the registry has no field for.

The status follows the registry both ways: an active organisation is Active here, an
inactive one Suspended. The KYC and contact checks A2C makes before activating a bank it
onboarded itself do not apply: the registry onboarded this one.

Runs every 15 minutes (`hooks.scheduler_events`) and when a partner login names a bank A2C
does not have yet (`sync_if_stale`).
"""

import re

import frappe
import requests
from frappe import _

from oan_a2c.a2c_marketplace.registry_agents import (
	TIMEOUT,
	_same,
	_search,
	_service_token,
	_settings,
)
from oan_a2c.a2c_marketplace.registry_location import location_fields
from oan_a2c.api.v1.consent.openg2p_client import _csrf_headers, _display_value, _search_envelope

DOCTYPE = "A2C Participating Bank"
ENTITY_TYPE = "BANK"
# The registry's `record_status` for each A2C status it can set.
ACTIVE = "ACTIVE"
INACTIVE = "INACTIVE"

# The registry's field for each A2C bank field it owns, in the full record.
FIELD_MAP = {
	"bank_name": "legal_name",
	"bank_code": "tin",
	"partner_id": "partner_id",
	"brand_name": "brand_name",
	"website": "website",
	"registered_email": "email",
	"registered_phone": "mobile_number",
	"registered_street": "address_line_1",
	"registered_postal_code": "postal_code",
	"gro_name": "gro_name",
	"gro_mobile": "gro_mobile",
	"ops_name": "ops_name",
	"ops_mobile": "ops_mobile",
}
# The registry takes an Ethiopian number as typed locally (0911234567); A2C stores it in international form.
PHONE_FIELDS = ("registered_phone", "gro_mobile", "ops_mobile")


def _international(number: str) -> str:
	"""`0911234567` or `251911234567` as `+251911234567`; anything else is left for A2C to validate."""
	digits = number.replace(" ", "").replace("-", "")
	if re.fullmatch(r"0[79]\d{8}", digits):
		return "+251" + digits[1:]
	if re.fullmatch(r"251[79]\d{8}", digits):
		return "+" + digits
	return number


# The registry's own files: the logo is the record's image, the KYC document sits in this section.
FILE_FIELDS = ("logo", "kyc_document")
KYC_SECTION_ID = "org_documents_section_04"
# Every bank field the registry owns; A2C refuses its own edits of these.
REGISTRY_OWNED_FIELDS = frozenset(FIELD_MAP) | {
	"registered_region",
	"registered_zone",
	"registered_woreda_district",
	"registered_kebele_village",
	"entity_type",
	*FILE_FIELDS,
}

PAGE_SIZE = 100
# A guard against a registry that never returns a short page.
MAX_PAGES = 50
# A partner login for an unknown bank may trigger a pass at most this often.
STALE_AFTER_SECONDS = 60
LAST_RUN_CACHE_KEY = "bank_registry_sync_last_run"


def _organisations(record_status: str) -> list[dict]:
	"""Every bank organisation with this `record_status`; the registry hides inactive ones unless asked."""
	s = _settings()
	token = _service_token()
	hits: list[dict] = []
	for page in range(MAX_PAGES):
		batch = _search(
			s.participant_registry_api_url,
			s.organisation_register_id,
			token,
			"",
			{"entity_type": {"eq": ENTITY_TYPE}, "record_status": {"eq": record_status}},
			page * PAGE_SIZE,
			PAGE_SIZE,
		)
		hits += batch
		if len(batch) < PAGE_SIZE:
			break
	# The registry drops a filter it does not know, so keep only what was asked for.
	return [h for h in hits if _same(_display_value(h, "entity_type"), ENTITY_TYPE)]


def sync_banks() -> dict:
	"""One pass over the Organisation register. Returns how many banks were created, updated or skipped."""
	s = _settings()
	counts = {"created": 0, "updated": 0, "skipped": 0}
	if not (s.participant_registry_api_url and s.organisation_register_id):
		return counts

	for record_status in (ACTIVE, INACTIVE):
		for hit in _organisations(record_status):
			try:
				counts[_apply(hit, record_status)] += 1
			except Exception:
				counts["skipped"] += 1
				frappe.log_error(
					frappe.get_traceback(), f"Bank registry sync: {hit.get('functional_record_id')}"
				)
	frappe.cache().set_value(LAST_RUN_CACHE_KEY, frappe.utils.now())
	return counts


def sync_if_stale() -> None:
	"""A pass, unless one ran in the last minute, so a burst of logins does not hammer the registry."""
	last = frappe.cache().get_value(LAST_RUN_CACHE_KEY)
	if last and frappe.utils.time_diff_in_seconds(frappe.utils.now(), last) < STALE_AFTER_SECONDS:
		return
	try:
		sync_banks()
	except Exception:
		# A registry that is down must not turn a login into a server error.
		frappe.log_error(frappe.get_traceback(), "Bank registry sync (login)")


def _record(internal_record_id: str) -> dict:
	"""The registry's full record of an organisation (the search returns only a few of its fields)."""
	s = _settings()
	envelope = _search_envelope(s.organisation_register_id, "")
	envelope["request_body"] = {
		"request_payload": {
			"subject_register_id": s.organisation_register_id,
			"subject_record_id": internal_record_id,
		}
	}
	try:
		response = requests.post(
			f"{s.participant_registry_api_url}/register-data/get_subject_record",
			json=envelope,
			headers={"Authorization": f"Bearer {_service_token()}", **_csrf_headers()},
			timeout=TIMEOUT,
		)
		response.raise_for_status()
		body = response.json()
	except (requests.exceptions.RequestException, ValueError) as e:
		raise RuntimeError(f"Organisation record {internal_record_id} could not be read: {e}") from e
	header = body.get("response_header") or {}
	if str(header.get("response_status", "")).upper() == "ERROR":
		raise RuntimeError(
			f"Organisation record {internal_record_id}: {header.get('response_error_message')}"
		)
	return (body.get("response_body") or {}).get("response_payload") or {}


def _apply(hit: dict, record_status: str) -> str:
	partner_id = (_display_value(hit, "partner_id") or "").strip()
	tin = (_display_value(hit, "tin") or "").strip()
	internal_record_id = hit.get("internal_record_id")
	if not (partner_id and tin and internal_record_id):
		return "skipped"

	# A bank registered in A2C before the registry knew it has the TIN but no partner_id yet.
	name = frappe.db.get_value(DOCTYPE, {"partner_id": partner_id}) or frappe.db.get_value(
		DOCTYPE, {"bank_code": tin}
	)
	# Only a record the registry approved again since the last pass is read in full.
	approved_at = hit.get("last_approved_at")
	seen_key = f"bank_registry_seen:{partner_id}"
	if name and approved_at and frappe.cache().get_value(seen_key) == approved_at:
		return _follow_status(name, record_status)

	record = _record(internal_record_id)
	values = {field: (str(record.get(source) or "").strip()) for field, source in FIELD_MAP.items()}
	location = location_fields(record)
	values.update(
		{
			"registered_region": str(location["region_name"] or "").strip(),
			"registered_zone": str(location["zone_name"] or "").strip(),
			"registered_woreda_district": str(location["woreda_name"] or "").strip(),
			"registered_kebele_village": str(location["kebele_name"] or "").strip(),
		}
	)
	for field in PHONE_FIELDS:
		values[field] = _international(values[field])
	if not (values["bank_name"] and values["bank_code"]):
		return "skipped"

	if not name:
		# The registry has no country for an organisation (its `country_code` is empty) and A2C
		# requires one; the marketplace serves Ethiopia.
		doc = frappe.get_doc(
			{
				"doctype": DOCTYPE,
				"entity_type": "Bank",
				"registered_country": "Ethiopia",
				# Registry approval does not open A2C to a bank; a platform admin ticks it.
				"a2c_enabled": 0,
				**values,
			}
		)
		doc.insert(ignore_permissions=True)
		result = "created"
	else:
		doc = frappe.get_doc(DOCTYPE, name)
		changes = {f: v for f, v in values.items() if (doc.get(f) or "") != v}
		if changes:
			doc.update(changes)
		result = "updated" if changes else "skipped"

	if _attach_files(doc, record):
		result = "updated" if result == "skipped" else result
	if doc.status != _status_for(record_status):
		doc.status = _status_for(record_status)
		result = "updated" if result == "skipped" else result
	if result != "skipped" or doc.has_value_changed("status"):
		doc.save(ignore_permissions=True)
	if approved_at:
		frappe.cache().set_value(seen_key, approved_at)
	return result


def _status_for(record_status: str) -> str:
	"""A2C's status for a registry organisation: Active while it is, Suspended once it is not."""
	return "Active" if record_status == ACTIVE else "Suspended"


def _follow_status(name: str, record_status: str) -> str:
	"""Bring a bank whose record the registry has not touched since the last pass to its status."""
	target = _status_for(record_status)
	if frappe.db.get_value(DOCTYPE, name, "status") == target:
		return "skipped"
	doc = frappe.get_doc(DOCTYPE, name)
	doc.status = target
	doc.save(ignore_permissions=True)
	return "updated"


def _attach_files(doc, record: dict) -> bool:
	"""Copy the logo and KYC document from the registry's presigned links; True if either changed."""
	documents = {d.get("document_id"): d for d in record.get("documents") or []}
	wanted = {
		"logo": documents.get(record.get("record_image_document_id")),
		"kyc_document": next((d for d in documents.values() if d.get("section_id") == KYC_SECTION_ID), None),
	}
	changed = False
	for field, document in wanted.items():
		if not (document and document.get("presigned_url")):
			continue
		# Named after the registry's document id, so an unchanged file is not fetched again.
		file_name = f"{document['document_id']}-{document.get('source_filename') or field}"
		current = doc.get(field)
		if current and current.rsplit("/", 1)[-1] == file_name:
			continue
		try:
			response = requests.get(document["presigned_url"], timeout=TIMEOUT)
			response.raise_for_status()
		except requests.exceptions.RequestException as e:
			frappe.log_error(f"Registry file {file_name} not copied: {e}", "Bank registry sync")
			continue
		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": file_name,
				"attached_to_doctype": DOCTYPE,
				"attached_to_name": doc.name,
				"attached_to_field": field,
				"is_private": 1 if field == "kyc_document" else 0,
				"content": response.content,
			}
		).insert(ignore_permissions=True)
		doc.set(field, file.file_url)
		changed = True
	return changed


def is_registry_managed(bank: str) -> bool:
	"""A bank the registry knows (it has its `partner_id`): the registry owns its profile."""
	return bool(frappe.db.get_value(DOCTYPE, bank, "partner_id"))


def ensure_bank(partner_id: str) -> str | None:
	"""The A2C bank for `partner_id`, fetched from the registry when A2C does not have it yet."""
	name = frappe.db.get_value(DOCTYPE, {"partner_id": partner_id})
	if name:
		return name
	sync_if_stale()
	return frappe.db.get_value(DOCTYPE, {"partner_id": partner_id})


def refresh() -> None:
	"""The scheduled job."""
	if not frappe.db.get_single_value("A2C OpenG2P Settings", "participant_registry_api_url"):
		return
	counts = sync_banks()
	if counts["created"] or counts["updated"]:
		frappe.logger("bank_registry_sync").info(f"Banks synced: {counts}")


@frappe.whitelist()
def resync_bank(registry_id: str) -> dict:
	"""Re-read one registry bank after a one-off A2C sync correction."""
	frappe.has_permission("A2C Participating Bank", "delete", throw=True)
	registry_id = str(registry_id or "").strip()
	if not registry_id:
		frappe.throw(_("A registry record ID is required."), frappe.ValidationError)

	matches = [
		(hit, status)
		for status in (ACTIVE, INACTIVE)
		for hit in _organisations(status)
		if registry_id
		in {str(hit.get("functional_record_id") or ""), str(hit.get("internal_record_id") or "")}
	]
	if len(matches) != 1:
		frappe.throw(
			_("Expected one registry organisation for {0}; found {1}.").format(registry_id, len(matches)),
			frappe.ValidationError,
		)
	partner_id = str(_display_value(matches[0][0], "partner_id") or "").strip()
	if not partner_id:
		frappe.throw(
			_("Registry organisation {0} has no partner_id.").format(registry_id), frappe.ValidationError
		)
	frappe.cache().delete_value(f"bank_registry_seen:{partner_id}")
	hit, status = matches[0]
	result = _apply(hit, status)
	return {"registry_id": registry_id, "result": result}
