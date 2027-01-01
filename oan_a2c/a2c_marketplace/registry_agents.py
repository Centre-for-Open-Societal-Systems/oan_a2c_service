"""The agents a lead can be handed to, read from the registries.

Two kinds, one list:
- `da`: Development Agents, from the DA registry, narrowed to the lead's kebele.
- `bank_agent`: Bank Agents, from the Participant Registry's Staff register, narrowed to the
  caller's bank and the lead's woreda. The woreda is matched from the full record's hierarchy,
  with flat registry columns used only for old records without a hierarchy.

Every read uses one `staff`-realm service account. A bank login reaches both registries;
any other login (the ATI helpdesk) reaches the DA registry only. The DA scope is the same
for both: the lead's kebele.

A filter the registry does not know is dropped without an error, which would list everyone.
So each hit is checked again here against what was asked for, and a hit that does not match
is left out.
"""

import json
import uuid

import frappe
import requests
from frappe import _
from frappe.utils import now_datetime

from oan_a2c.a2c_marketplace.permissions import get_user_bank
from oan_a2c.a2c_marketplace.registry_location import location_fields
from oan_a2c.api.v1.consent.openg2p_client import _csrf_headers, _display_value, _search_envelope

DA = "da"
BANK_AGENT = "bank_agent"
BANK_AGENT_ROLE = "BANK_AGENT"

TOKEN_CACHE_KEY = "registry_agents_staff_token"
TIMEOUT = (3, 10)
# Page size when reading all of a bank's agents.
SCAN_PAGE = 100


def caller_sources(user: str | None = None) -> list[str]:
	"""The agent sources `user` may pick from: both for a bank login, the DA registry otherwise.

	A bank login is a user bound to a bank by its User Permission, which the partner-realm
	sign-in creates (`on_delegated_login`).
	"""
	return [DA, BANK_AGENT] if get_user_bank(user or frappe.session.user) else [DA]


def _settings():
	return frappe.get_cached_doc("A2C OpenG2P Settings")


def _service_token() -> str:
	"""The one `staff`-realm service-account token, for the registries a bank login reads."""
	cached = frappe.cache().get_value(TOKEN_CACHE_KEY)
	if cached:
		return cached

	s = _settings()
	secret = s.get_password("staff_client_secret", raise_exception=False)
	if not (s.keycloak_url and s.staff_client_id and secret):
		frappe.throw(_("The registry agent list is not configured. Please contact the administrator."))

	try:
		response = requests.post(
			f"{s.keycloak_url}/realms/{s.staff_realm or 'staff'}/protocol/openid-connect/token",
			data={
				"grant_type": "client_credentials",
				"client_id": s.staff_client_id,
				"client_secret": secret,
			},
			timeout=TIMEOUT,
		)
	except requests.exceptions.RequestException as e:
		frappe.log_error(f"Keycloak connection error: {e}", "OpenG2P Connection", defer_insert=True)
		frappe.throw(_("Unable to reach the registry. Please try again later."))
	if not response.ok:
		frappe.log_error(
			f"Staff token request failed for client {s.staff_client_id}: {response.status_code}",
			"OpenG2P Authentication",
			defer_insert=True,
		)
		frappe.throw(_("Unable to authenticate with the registry. Please try again later."))

	body = response.json()
	frappe.cache().set_value(
		TOKEN_CACHE_KEY, body["access_token"], expires_in_sec=max(int(body.get("expires_in") or 300) - 30, 30)
	)
	return body["access_token"]


def _search(base_url, register_id, token, search_text, filter_by, start, page_length) -> list[dict]:
	envelope = _search_envelope(register_id, search_text)
	pagination = envelope["request_body"]["pagination_request"]
	pagination.update(
		current_page=(start // page_length) + 1,
		page_size=page_length,
		filter_by=json.dumps(filter_by),
	)
	try:
		response = requests.post(
			f"{base_url}/register-data/search_in_a_register",
			json=envelope,
			headers={"Authorization": f"Bearer {token}", **_csrf_headers()},
			timeout=TIMEOUT,
		)
		response.raise_for_status()
		body = response.json()
	except (requests.exceptions.RequestException, ValueError) as e:
		frappe.log_error(f"Registry agent search failed: {e!s}", "OpenG2P Error", defer_insert=True)
		frappe.throw(_("Unable to list agents from the registry. Please try again later."))

	header = body.get("response_header") or {}
	if str(header.get("response_status", "")).upper() == "ERROR":
		frappe.log_error(
			f"Registry agent search error {header.get('response_error_code')}: "
			f"{header.get('response_error_message')}",
			"OpenG2P Error",
			defer_insert=True,
		)
		frappe.throw(_("Unable to list agents from the registry. Please try again later."))
	return (body.get("response_body") or {}).get("response_payload") or []


def _email(hit) -> str | None:
	"""A hit's email: the registry sends it among the display fields, not as a top-level key."""
	return hit.get("email") or _display_value(hit, "email")


def _same(a, b) -> bool:
	return str(a or "").strip().casefold() == str(b or "").strip().casefold() != ""


def _bank_agents_in_woreda(partner_id, woreda, woreda_code, search) -> list[dict]:
	"""Every Bank Agent hit of `partner_id` in the woreda.

	The search neither returns nor filters on the hierarchy, so each of the bank's agents is
	read in full. The hierarchy code is preferred; the name handles an unlinked A2C woreda.
	"""
	from oan_a2c.a2c_marketplace.registry_staff import get_record

	s = _settings()
	token = _service_token()
	filters = {"organisation_id": {"eq": partner_id}, "role": {"eq": BANK_AGENT_ROLE}}
	found, start = [], 0
	while True:
		hits = _search(
			s.participant_registry_api_url, s.staff_register_id, token, search, filters, start, SCAN_PAGE
		)
		for h in hits:
			if not (
				_same(_display_value(h, "organisation_id"), partner_id)
				and _same(_display_value(h, "role"), BANK_AGENT_ROLE)
				and _email(h)
			):
				continue
			location = location_fields(get_record(h.get("internal_record_id")))
			code = location.get("woreda_code")
			if _same(code, woreda_code) if woreda_code else _same(location.get("woreda_name"), woreda):
				found.append(h)
		if len(hits) < SCAN_PAGE:
			return found
		start += SCAN_PAGE


def list_agents(
	source, *, bank, woreda, kebele, woreda_code=None, search="", start=0, page_length=20
) -> tuple[list[dict], bool]:
	"""One page of agents of `source` for a lead in `woreda` / `kebele`; `bank` is the caller's bank, or None.

	Returns `(agents, has_next)`. Each agent is `{kind, agent_id, full_name, email, region}`;
	one without a way to sign in (no email for a bank agent, no id for a DA) is left out, so
	a page can hold fewer than `page_length` and still have a next one.
	"""
	if source not in caller_sources():
		frappe.throw(_("You cannot list {0} agents.").format(source), frappe.PermissionError)

	s = _settings()
	if source == BANK_AGENT:
		partner_id = frappe.db.get_value("A2C Participating Bank", bank, "partner_id")
		if not (s.participant_registry_api_url and s.staff_register_id and partner_id):
			return [], False
		if not (woreda_code or woreda):
			return [], False
		hits = _bank_agents_in_woreda(partner_id, woreda, woreda_code, search)
		page = hits[start : start + page_length]
		return [_agent(BANK_AGENT, h, _email(h), woreda) for h in page], len(hits) > start + page_length

	if not (s.da_registry_api_url and s.da_register_id and kebele):
		return [], False
	hits = _search(
		s.da_registry_api_url,
		s.da_register_id,
		_service_token(),
		search,
		{"kebele_name": {"eq": kebele}},
		start,
		page_length,
	)
	agents = [
		_agent(DA, h, _email(h), _display_value(h, "woreda_name"))
		for h in hits
		if _same(_display_value(h, "kebele_name"), kebele) and h.get("functional_record_id")
	]
	return _with_da_services_user(agents), len(hits) == page_length


def _with_da_services_user(agents: list[dict]) -> list[dict]:
	"""Only the DAs a visit can be planned for: those with a `User` on DA Services.

	Fails open: when DA Services cannot be asked, all are listed, so that its outage does not
	stop lead assignment. Scheduling a visit still refuses a DA with no `User` there.
	"""
	# Imported here: da_services_client imports this module.
	from oan_a2c.api.v1 import da_services_client

	if not (agents and da_services_client.enabled()):
		return agents
	signed_in = da_services_client.signed_in_da_ids()
	if signed_in is None:
		return agents
	return [a for a in agents if a["agent_id"].upper() in signed_in]


def _agent(kind, hit, email, region) -> dict:
	return {
		"kind": kind,
		"agent_id": hit.get("functional_record_id"),
		"full_name": hit.get("record_name") or hit.get("functional_record_id"),
		"email": email or "",
		"region": region or "",
	}


def _get_subject_record(base_url: str, register_id: str, record_id: str) -> dict:
	"""Fetch the full record from the Participant Registry or DA registry."""
	body = {
		"request_header": {
			"request_id": str(uuid.uuid4()),
			"request_timestamp": now_datetime().isoformat(),
			"sender_app_mnemonic": "a2c",
			"sender_app_url": frappe.utils.get_url(),
		},
		"request_body": {
			"request_payload": {
				"subject_register_id": register_id,
				"subject_record_id": record_id,
			}
		},
	}
	try:
		response = requests.post(
			f"{base_url}/register-data/get_subject_record",
			json=body,
			headers={"Authorization": f"Bearer {_service_token()}", **_csrf_headers()},
			timeout=TIMEOUT,
		)
		response.raise_for_status()
		data = response.json()
	except (requests.exceptions.RequestException, ValueError) as e:
		raise RuntimeError(f"Registry get_subject_record failed: {e!s}") from e

	header = data.get("response_header") or {}
	if str(header.get("response_status", "")).upper() == "ERROR":
		raise RuntimeError(
			f"Registry get_subject_record error {header.get('response_error_code')}: "
			f"{header.get('response_error_message')}"
		)
	payload = (data.get("response_body") or {}).get("response_payload")
	if not isinstance(payload, dict) or not payload:
		raise LookupError(f"Registry record {record_id} returned empty payload")
	return payload


def _registry_target(source: str) -> tuple[str, str]:
	s = _settings()
	if source == "staff":
		return s.participant_registry_api_url, s.staff_register_id
	if source == "da":
		return s.da_registry_api_url, s.da_register_id
	raise ValueError(f"Unknown registry source: {source}")


def registry_profile(user: str, *, source: str, registry_id: str) -> dict:
	"""Fetch personal fields strictly from `user`'s registry record.

	Raises when the registry is unconfigured, unreachable, returns an error, or holds no
	matching record so callers can log through oplog and decide how to handle failure.
	"""
	base_url, register_id = _registry_target(source)
	registry_id = (registry_id or "").strip().upper()
	if not (base_url and register_id and registry_id):
		raise LookupError(f"Registry '{source}' is not configured or user has no registry ID")
	hits = _search(base_url, register_id, _service_token(), registry_id, {}, 0, 10)
	# search_text also matches names and phones, so only this ID counts.
	match = next((h for h in hits if _same(h.get("functional_record_id"), registry_id)), None)
	if not match:
		raise LookupError(f"No '{source}' registry record found for {registry_id}")
	record_id = match.get("internal_record_id")
	if not record_id:
		raise LookupError(f"Registry hit for {registry_id} has no internal_record_id")
	record = _get_subject_record(base_url, register_id, record_id)
	full_name = (
		str(record.get("record_name") or "").strip()
		or " ".join(
			str(record.get(k) or "").strip()
			for k in ("first_name", "middle_name", "last_name")
			if str(record.get(k) or "").strip()
		)
		or None
	)
	email = str(record.get("email") or "").strip() or None
	gender = str(record.get("gender") or "").strip() or None
	phone_number = str(record.get("mobile_number") or "").strip() or None
	language = str(record.get("language") or record.get("language_code") or "").strip() or None
	return {
		"full_name": full_name,
		"email": email,
		"gender": gender,
		"phone_number": phone_number,
		"language": language,
	}


def registry_mobile(user: str) -> str | None:
	"""The mobile number `user`'s own registry holds for them, or None.

	Bank staff are in the Participant Registry's Staff register, anyone else in the DA registry.
	Either way their registry ID (DA-ID or Staff ID) is their login's `preferred_username`,
	kept uppercased as `User.username`.
	"""
	s = _settings()
	if get_user_bank(user):
		base_url, register_id = s.participant_registry_api_url, s.staff_register_id
	else:
		base_url, register_id = s.da_registry_api_url, s.da_register_id
	registry_id = (frappe.db.get_value("User", user, "username") or "").upper()
	if not (base_url and register_id and registry_id):
		return None
	hits = _search(base_url, register_id, _service_token(), registry_id, {}, 0, 10)
	# search_text also matches names and phones, so only this ID counts.
	match = next((h for h in hits if _same(h.get("functional_record_id"), registry_id)), None)
	return _display_value(match, "mobile_number") if match else None


def user_for_agent(kind, agent_id, email) -> str | None:
	"""The A2C user who is this registry agent, or None until they first sign in."""
	# Both DA-ID and Staff ID are stored uppercased in User.username from the login's
	# preferred_username. Matching by registry ID avoids cross-bank or cross-role
	# collisions when accounts share an email address.
	agent_id = (agent_id or "").strip()
	if agent_id:
		return frappe.db.get_value("User", {"username": agent_id.upper(), "enabled": 1}, "name")
	if kind == DA:
		return None
	from oan_a2c.api.auth import user_by_email

	user = user_by_email(email)
	return user if user and frappe.db.get_value("User", user, "enabled") else None
