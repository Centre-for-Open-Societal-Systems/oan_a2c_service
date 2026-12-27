"""Field visits in DA Services, written as the `staff`-realm service account.

A2C keeps its own `A2C Visit Schedule` row (lead, area, bank users' view) and mirrors it to a
`DA Visit`. With `da_services_url` empty on `A2C OpenG2P Settings`, visits stay local.

A DA has the same `User` name on both sites: oan_auth_service derives it from the login option
key and the IAM `sub`.
"""

from urllib.parse import quote

import frappe
import requests
from frappe import _

from oan_a2c.a2c_marketplace.registry_agents import TIMEOUT, _service_token
from oan_a2c.api.v1.consent.openg2p_client import _csrf_headers

# Paths on the DA Services gateway host, which puts `/api` back before Frappe.
BASE_PATH = "/v1/da-services/visits"
AGENTS_PATH = "/v1/da-services/agents"

SIGNED_IN_CACHE_KEY = "da_services_signed_in_da_ids"
# Short, so a DA who has just signed in shows up soon. A failure is kept for less.
SIGNED_IN_TTL, SIGNED_IN_RETRY_TTL = 60, 30
# The most DAs DA Services returns in one page.
AGENTS_PAGE = 500


def base_url() -> str:
	return (frappe.get_cached_doc("A2C OpenG2P Settings").da_services_url or "").rstrip("/")


def enabled() -> bool:
	return bool(base_url())


def signed_in_da_ids() -> set[str] | None:
	"""DA-IDs that have a `User` on DA Services, or None when it cannot tell.

	A visit can only be planned for those. Interim, until DA users are provisioned before
	their first sign-in.
	"""
	cached = frappe.cache().get_value(SIGNED_IN_CACHE_KEY)
	if cached is None:
		ids = _read_signed_in_da_ids()
		cached = {"ids": ids}
		frappe.cache().set_value(
			SIGNED_IN_CACHE_KEY,
			cached,
			expires_in_sec=SIGNED_IN_RETRY_TTL if ids is None else SIGNED_IN_TTL,
		)
	return None if cached["ids"] is None else set(cached["ids"])


def _read_signed_in_da_ids() -> list[str] | None:
	"""Every page of the DA Services agent list, which names each agent's `user` or null."""
	ids, start = [], 0
	try:
		# DA Services passes these headers on to the DA registry, which wants the CSRF pair.
		headers = {"Authorization": f"Bearer {_service_token()}", **_csrf_headers()}
		while True:
			response = requests.get(
				f"{base_url()}{AGENTS_PATH}",
				params={"limit": AGENTS_PAGE, "start": start},
				headers=headers,
				timeout=TIMEOUT,
			)
			response.raise_for_status()
			body = response.json()
			if isinstance(body.get("message"), dict):
				body = body["message"]
			data = body["data"]
			ids += [agent["da_id"].upper() for agent in data["agents"] if agent["user"]]
			start += AGENTS_PAGE
			if start >= data["total"]:
				return ids
	except (
		requests.exceptions.RequestException,
		frappe.ValidationError,
		ValueError,
		KeyError,
		TypeError,
	) as e:
		frappe.log_error(f"DA Services agent list failed: {e}", "DA Services", defer_insert=True)
		return None


def plan(payload: dict) -> str:
	"""Create a DA Visit and return its id."""
	return _post("", payload)["name"]


def reschedule(visit_id: str, *, scheduled_date: str, scheduled_time: str, reason: str | None = None) -> str:
	"""DA Services supersedes the visit with a new one; return the new id."""
	payload = {"scheduled_date": scheduled_date, "scheduled_time": scheduled_time, "reason": reason}
	return _post(f"/{quote(visit_id, safe='')}/reschedule", payload)["name"]


def cancel(visit_id: str) -> None:
	_post(f"/{quote(visit_id, safe='')}/cancel", {})


def _post(path: str, payload: dict) -> dict:
	unavailable = _("Visit scheduling is unavailable. Please try again later.")
	try:
		response = requests.post(
			f"{base_url()}{BASE_PATH}{path}",
			json=payload,
			headers={"Authorization": f"Bearer {_service_token()}"},
			timeout=TIMEOUT,
		)
		body = response.json()
	except (requests.exceptions.RequestException, ValueError) as e:
		frappe.log_error(f"DA Services request failed: {e}", "DA Services", defer_insert=True)
		frappe.throw(unavailable, frappe.ServiceUnavailableError)

	if isinstance(body.get("message"), dict):
		body = body["message"]
	if response.ok and body.get("status") != "error" and isinstance(body.get("data"), dict):
		return body["data"]

	frappe.log_error(
		f"DA Services answered {response.status_code} on {path or '/'}: {body.get('message')}",
		"DA Services",
		defer_insert=True,
	)
	# 401 and 403 are about A2C's service account, not about what the caller sent.
	if response.status_code >= 500 or response.status_code in (401, 403):
		frappe.throw(unavailable, frappe.ServiceUnavailableError)
	message = body.get("message")
	frappe.throw(message if isinstance(message, str) else unavailable, frappe.ValidationError)
