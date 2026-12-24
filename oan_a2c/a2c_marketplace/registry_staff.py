"""A bank's people, added and changed in the Participant Registry's Staff register.

A Bank Admin who invites or changes a team member in A2C does it here: the registry makes the
person's sign-in in Keycloak's `partner` realm and mails them a link to set their password.
A2C creates no user and no password for them; the person gets their A2C user and bank binding
at their first partner sign-in (`on_delegated_login`).

The contract is the registry's docs/a2c-staff-api.md. The calls go out with the same
`staff`-realm service account the agent lists use.
"""

import json
import time
import uuid

import frappe
import requests
from frappe import _
from frappe.utils import now_datetime

from oan_a2c.a2c_marketplace.registry_agents import (
	_email,
	_same,
	_service_token,
	_settings,
)
from oan_a2c.api.v1.consent.openg2p_client import _csrf_headers, _display_value

TIMEOUT = (3, 15)

# The admin form (A2C's alone) and the sections of the Staff register it fills.
ADMIN_FORM_ID = "9c4f5a1b-7d0e-4f6a-8b5c-1e8d4b0f6c13"
STAFF_TAB_ID = "staff_details_tab"
IDENTITY, CONTACT, BANK, RECORD = (
	"staff_identity_section_01",
	"staff_contact_section_02",
	"staff_bank_section_03",
	"staff_record_section_00",
)

# A2C role <-> the registry's role. A Bank Admin cannot be made or changed from A2C.
REGISTRY_ROLE = {"A2C Bank Agent": "BANK_AGENT", "A2C Bank Helpdesk": "BANK_HELPDESK"}
A2C_ROLE = {v: k for k, v in REGISTRY_ROLE.items()}

# A change that follows another one is refused until the first is applied (a second or two).
APPLY_POLLS = 10
APPLY_WAIT = 1.0


def uses_registry(bank: str | None) -> bool:
	"""A bank the registry knows, with the staff API configured, has its people there."""
	if not bank:
		return False
	s = _settings()
	return bool(
		s.participant_registry_api_url
		and s.staff_register_id
		and frappe.db.get_value("A2C Participating Bank", bank, "partner_id")
	)


def _post(path: str, payload: dict, *, pagination: dict | None = None):
	s = _settings()
	body = {
		"request_header": {
			"request_id": str(uuid.uuid4()),
			"request_timestamp": now_datetime().isoformat(),
			"sender_app_mnemonic": "a2c",
			"sender_app_url": frappe.utils.get_url(),
		},
		"request_body": {"request_payload": payload},
	}
	if pagination:
		body["request_body"]["pagination_request"] = pagination
	try:
		response = requests.post(
			f"{s.participant_registry_api_url}{path}",
			json=body,
			headers={"Authorization": f"Bearer {_service_token()}", **_csrf_headers()},
			timeout=TIMEOUT,
		)
		response.raise_for_status()
		data = response.json()
	except (requests.exceptions.RequestException, ValueError) as e:
		frappe.log_error(f"Registry staff call {path} failed: {e!s}", "OpenG2P Error", defer_insert=True)
		frappe.throw(_("Unable to reach the registry. Please try again later."))

	header = data.get("response_header") or {}
	if str(header.get("response_status", "")).upper() == "ERROR":
		# The registry words its refusals for the Bank Admin ("This email is already registered…").
		frappe.log_error(
			f"Registry staff call {path} refused {header.get('response_error_code')}: "
			f"{header.get('response_error_message')}",
			"OpenG2P Error",
			defer_insert=True,
		)
		frappe.throw(
			header.get("response_error_message") or _("The registry refused this change."),
			frappe.ValidationError,
		)
	return (data.get("response_body") or {}).get("response_payload")


def _save_section(submission_id, section_id, record_id, row: dict):
	payload = {
		"submission_id": submission_id,
		"section_id": section_id,
		"section_register_id": _settings().staff_register_id,
		"form_id": ADMIN_FORM_ID,
		"register_id": _settings().staff_register_id,
		"section_payload": [
			{
				"edit_action": "ADD",
				"internal_record_id": record_id or "",
				"link_internal_record_id": "",
				**row,
			}
		],
	}
	saved = _post("/intake-form-data/save_intake_form_submission", payload)
	submission_id = saved["submission_id"]
	records = next(
		(
			sp.get("records") or []
			for sp in saved.get("section_payloads") or []
			if sp.get("section_id") == section_id
		),
		[],
	)
	return submission_id, (records[0].get("internal_record_id") if records else record_id)


def geo_hierarchy(woreda_area: str) -> dict:
	"""The registry's `geo_code_hierarchy_json` for an A2C woreda (`woreda-ET010101`)."""
	area = frappe.db.get_value(
		"A2C Administrative Area",
		woreda_area,
		["name", "area_name", "level_name", "parent_administrative_area"],
		as_dict=True,
	)
	if not area or area.level_name != "Woreda":
		frappe.throw(_("Choose a woreda."), frappe.ValidationError)

	chain, node = [], area
	while node and node.level_name in ("Woreda", "Zone", "Region"):
		chain.append(node)
		parent = node.parent_administrative_area
		node = (
			frappe.db.get_value(
				"A2C Administrative Area",
				parent,
				["name", "area_name", "level_name", "parent_administrative_area"],
				as_dict=True,
			)
			if parent
			else None
		)
	chain.reverse()
	if [n.level_name for n in chain] != ["Region", "Zone", "Woreda"]:
		frappe.throw(_("Choose a woreda."), frappe.ValidationError)
	return {
		"lowest_level_value_id": area.name,
		"hierarchy": [
			{
				"level": n.level_name.lower(),
				"level_id": f"level-{n.level_name.lower()}",
				"level_mnemonic": n.level_name.lower(),
				"level_value_id": n.name,
				"level_value_mnemonic": n.area_name,
			}
			for n in chain
		],
	}


def add_member(
	*,
	bank: str,
	first_name: str,
	middle_name: str,
	last_name: str,
	gender: str,
	language: str,
	email: str,
	phone: str,
	role: str,
	woreda: str | None,
) -> None:
	"""Add a Bank Agent or Bank Helpdesk to `bank` and send it for the registry to apply."""
	partner_id = frappe.db.get_value("A2C Participating Bank", bank, "partner_id")
	bank_row = {"organisation_id": partner_id, "role": REGISTRY_ROLE[role]}
	if woreda:
		bank_row["geo_lowest_level_value_id"] = woreda
		bank_row["geo_code_hierarchy_json"] = geo_hierarchy(woreda)

	submission_id, record_id = _save_section(
		None,
		IDENTITY,
		None,
		{
			"first_name": first_name,
			"middle_name": middle_name,
			"last_name": last_name,
			"gender": gender,
			"language": language,
		},
	)
	submission_id, record_id = _save_section(
		submission_id, CONTACT, record_id, {"email": email, "mobile_number": phone}
	)
	submission_id, record_id = _save_section(submission_id, BANK, record_id, bank_row)
	_post("/intake-form-data/finalize_intake_form_submission", {"submission_id": submission_id})
	frappe.logger("oan_a2c").info(
		f"registry staff added by={frappe.session.user} bank={bank} email={email} submission={submission_id}"
	)


def _row(hit: dict) -> dict:
	status = str(_display_value(hit, "record_status") or hit.get("record_status") or "ACTIVE").upper()
	role = str(_display_value(hit, "role") or "").upper()
	return {
		"registry_id": hit.get("internal_record_id"),
		"staff_id": hit.get("functional_record_id"),
		"email": _email(hit) or "",
		"full_name": hit.get("record_name") or "",
		"role": A2C_ROLE.get(role, role),
		"enabled": 0 if status == "INACTIVE" else 1,
		"organisation_id": _display_value(hit, "organisation_id"),
	}


def _search(search_text: str, filter_by: str = "", page_size: int = 100) -> list[dict]:
	hits = _post(
		"/register-data/search_in_a_register",
		{"register_id": _settings().staff_register_id},
		pagination={
			"current_page": 1,
			"page_size": page_size,
			"search_text": search_text,
			"sort_by": "",
			"filter_by": filter_by,
		},
	)
	return hits or []


def _members(bank: str, search_text: str = "") -> list[dict]:
	"""The bank's people matching `search_text`, active and inactive. The registry's search
	returns active records only unless asked for the others."""
	partner_id = frappe.db.get_value("A2C Participating Bank", bank, "partner_id")
	rows = []
	for status in ("ACTIVE", "INACTIVE"):
		for hit in _search(
			search_text,
			json.dumps({"organisation_id": {"eq": partner_id}, "record_status": {"eq": status}}),
		):
			row = _row(hit)
			# The registry drops a filter it does not know, which would list every bank's people.
			if _same(row["organisation_id"], partner_id) and row["registry_id"]:
				row["enabled"] = 1 if status == "ACTIVE" else 0
				rows.append(row)
	return rows


def list_members(bank: str) -> list[dict]:
	"""The bank's agents and helpdesk, active and inactive, from the Staff register."""
	return _members(bank)


def members_with_email(bank: str, email: str) -> list[dict]:
	"""The bank's records holding `email`, active ones first. There can be several: the
	registry frees an email when its holder is made Inactive."""
	return [row for row in _members(bank, email) if _same(row["email"], email)]


def find_member(bank: str, email: str, member_id: str | None = None) -> dict:
	"""The registry record of `email`, only when it belongs to `bank`. `member_id` picks one
	of several records with that email."""
	for row in members_with_email(bank, email):
		if not member_id or row["registry_id"] == member_id:
			return row
	frappe.throw(_("User not found."), frappe.DoesNotExistError)


def get_record(registry_id: str) -> dict:
	"""The full Staff record; the search returns only a few of its fields. The caller must
	have found `registry_id` in its own bank first."""
	return (
		_post(
			"/register-data/get_subject_record",
			{"subject_register_id": _settings().staff_register_id, "subject_record_id": registry_id},
		)
		or {}
	)


def _wait_applied(change_request_id: str) -> None:
	for _i in range(APPLY_POLLS):
		status = (
			_post("/change-requests/get_change_request", {"change_request_id": change_request_id}) or {}
		).get("approval_status")
		if status == "APPROVED":
			return
		if status == "REJECTED":
			frappe.throw(_("The registry did not apply this change."), frappe.ValidationError)
		time.sleep(APPLY_WAIT)
	frappe.throw(
		_("The registry has not applied this change yet. Check it in the registry."), frappe.ValidationError
	)


def change_member(registry_id: str, section_id: str, fields: dict) -> None:
	"""One change request on one section, applied (a second or two) before the caller sends the next."""
	s = _settings()
	created = _post(
		"/change-requests/create_change_request",
		{
			"register_id": s.staff_register_id,
			"tab_id": STAFF_TAB_ID,
			"section_id": section_id,
			"section_register_id": s.staff_register_id,
			"internal_record_id": registry_id,
			"change_payload": [{"internal_record_id": registry_id, "edit_action": "UPDATE", **fields}],
		},
	)
	if created and created.get("change_request_id"):
		_wait_applied(created["change_request_id"])
