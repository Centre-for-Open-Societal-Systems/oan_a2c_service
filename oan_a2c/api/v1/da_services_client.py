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

# The path on the DA Services gateway host, which puts `/api` back before Frappe.
BASE_PATH = "/v1/da-services/visits"


def base_url() -> str:
	return (frappe.get_cached_doc("A2C OpenG2P Settings").da_services_url or "").rstrip("/")


def enabled() -> bool:
	return bool(base_url())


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
