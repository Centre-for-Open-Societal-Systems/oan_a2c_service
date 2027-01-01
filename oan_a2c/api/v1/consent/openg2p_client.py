"""Client for the OpenG2P stack behind the consent flow.

Three services, two credentials:

- Registry staff API (`/register-data/search_in_a_register`) — finds the farmer
  by national ID. Called with the *caller's own* bearer token: Development Agents
  sign in through the OpenG2P IAM, so the token on this request is already one
  the registry accepts.
- Consent Manager partner portal (`/consent/v1/partner-portal/*`) — raises the
  OTP consent request and verifies the code the farmer received.
- Agri Stack composite (`/composite/v1/use-cases/{use case}/query`) — returns the
  farmer's registry data against the granted `consent_id`. The query is a signed
  envelope (detached RS256 JWS), not a bearer-token call.

The CM is called with the bank's *partner* token (Keycloak partner realm); the composite
is called with the partner's signing key. Both are configured in the `A2C OpenG2P
Settings` single doctype.
"""

import base64
import json
import os
import time
import uuid
from datetime import timedelta
from typing import Any

import frappe
import jwt
import requests
from frappe import _
from frappe.utils import now_datetime
from oan_auth_service.api import operational_log as oplog
from oan_auth_service.api.utils import to_tz_aware_iso
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from oan_a2c.a2c_marketplace.farmer_identity import is_farmer_id, subject_id_type_for

SETTINGS_DOCTYPE = "A2C OpenG2P Settings"
TOKEN_CACHE_KEY = "openg2p_partner_token"
LEGACY_SOURCE = "Aggregation Layer (legacy)"
TIMEOUT = (5, 15)


class DriftWarnModel(BaseModel):
	"""Base for OpenG2P response schemas.

	Keeps unexpected fields instead of silently dropping them (extra="allow")
	and logs a warning when OpenG2P returns fields we don't model — so API
	payload drift is surfaced without raising/breaking the flow.
	"""

	model_config = ConfigDict(extra="allow")

	# How long (seconds) to suppress duplicate drift Error Logs for the same
	# model + field signature, so a drifting OpenG2P endpoint doesn't flood the
	# Error Log table on every request.
	_DRIFT_LOG_TTL = 3600

	@model_validator(mode="after")
	def _warn_on_unexpected_fields(self):
		extra = self.model_extra or {}
		if extra:
			model_name = type(self).__name__
			field_keys = list(extra.keys())
			message = (
				f"OpenG2P response {model_name} returned unexpected fields (possible API drift): {field_keys}"
			)
			# Full, untruncated signal to the log file / dev console.
			frappe.logger().warning(message)
			# Persistent, UI-visible signal in the Error Log — this survives in
			# production (WARNING logs are dropped there) but is rate-limited so
			# sustained drift doesn't bloat the table.
			self._log_drift_error(model_name, field_keys, message)
		return self

	def _log_drift_error(self, model_name, field_keys, message):
		signature = f"{model_name}:{','.join(sorted(field_keys))}"
		try:
			# Resolve the underlying RedisWrapper regardless of whether
			# frappe.cache() returns it directly or the ClientCache wrapper,
			# so make_key / SET behave consistently across Frappe versions.
			cache = frappe.cache()
			redis = getattr(cache, "redis", cache)
			cache_key = redis.make_key(f"openg2p_drift_logged:{signature}")
			# SET NX EX: log only if the key isn't already present, and let it
			# expire after the TTL — one Error Log per drift signature per hour.
			was_set = redis.set(cache_key, 1, nx=True, ex=self._DRIFT_LOG_TTL)
			if was_set:
				frappe.log_error(title="OpenG2P API Drift", message=message)
		except Exception:
			# Never let observability break the response flow.
			pass


# ─── Response schemas ─────────────────────────────────────────────────────────


def _display_value(hit, field_name):
	return next(
		(f.get("value") for f in hit.get("display_fields") or [] if f.get("field_name") == field_name),
		None,
	)


def _search_envelope(register_id, search_text) -> dict:
	return {
		"request_header": {
			"request_id": str(uuid.uuid4()),
			"request_timestamp": now_datetime().isoformat(),
			"sender_app_mnemonic": "oan_a2c",
			"sender_app_url": frappe.utils.get_url(),
		},
		"request_body": {
			"pagination_request": {"current_page": 1, "page_size": 10, "search_text": search_text},
			"request_payload": {"register_id": register_id},
		},
	}


def _csrf_headers() -> dict:
	"""iam_core's CsrfMiddleware wants the double-submit pair on every POST, even with a bearer
	token: the same random value as X-CSRF-Token cookie and header."""
	csrf = frappe.generate_hash(length=32)
	return {"X-CSRF-Token": csrf, "Cookie": f"X-CSRF-Token={csrf}"}


def _location(hit, levels) -> dict:
	"""The place name at each admin level from a search hit; a level the register does not return is None."""
	return {f: str(_display_value(hit, f) or "").strip() or None for f in levels}


def _mask_phone(value) -> str | None:
	"""A phone number with the middle hidden, e.g. "+251910000123" -> "+251*****123"."""
	number = str(value or "").strip()
	if not number:
		return None
	head = number[:4] if number.startswith("+") and len(number) >= 8 else ""
	tail = number[-3:] if len(number) >= 8 else number[-2:]
	if len(number) <= len(head) + len(tail):
		return "*" * len(number)
	return head + "*" * (len(number) - len(head) - len(tail)) + tail


def _fayda_digits(value) -> str:
	"""A Fayda ID with any "FAN-" prefix and spacing removed, so IDs compare by their digits.

	A Farmer ID is only trimmed.
	"""
	text = str(value or "").strip()
	if is_farmer_id(text):
		return text
	return "".join(ch for ch in str(value or "") if ch.isdigit())


class AgentLookupResult(DriftWarnModel):
	internal_record_id: str
	register_id: str
	record_name: str | None = None
	# False when the record exists but is not ACTIVE in the registry.
	eligible: bool = True
	reason: str | None = None
	# Masked: the full number is only shared once the farmer consents.
	phone: str | None = None
	# A presigned storage URL; it stops working an hour after the registry issued it.
	image_url: str | None = None
	# Where the farmer lives: a name per configured location level, broadest first.
	location: dict[str, str | None] = {}


class SubjectId(DriftWarnModel):
	type: str
	value: str


class CMConsentRequest(DriftWarnModel):
	id: str
	status: str
	method: str | None = None
	use_case: str | None = None
	subject_id: SubjectId
	subject_identifiers: list[SubjectId] = []
	purpose: dict[str, Any] = {}
	grants: list[dict[str, Any]] = []
	valid_from: str | None = None
	valid_until: str | None = None
	created_by: str | None = None
	created_at: str | None = None
	submitted_at: str | None = None
	verified_by: str | None = None
	verified_at: str | None = None
	verification_note: str | None = None
	consent_id: str | None = None
	subject_authentication: dict[str, Any] | None = None
	# Where the code went, when it stops working, and what is left of the limits: wrong
	# codes on the current code, wrong codes over all codes, and resends. The code itself
	# is never returned.
	otp_channel: str | None = None
	otp_expires_at: str | None = None
	otp_attempts_left: int | None = None
	otp_failures_left: int | None = None
	otp_sends_left: int | None = None


class CMConsent(DriftWarnModel):
	consent_id: str
	status: str
	subject_id: SubjectId
	subject_identifiers: list[SubjectId] = []
	purpose: dict[str, Any] = {}
	grants: list[dict[str, Any]] = []
	valid_from: str | None = None
	valid_until: str | None = None
	assurance: dict[str, Any] | None = None
	use_case: str | None = None
	consent_request_id: str | None = None
	created_at: str | None = None
	revoked_at: str | None = None
	receipt_id: str | None = None


class CMBinding(DriftWarnModel):
	data_controller: str
	allowed_data_scopes: list[str] = []
	allowed_purposes: list[str] = []
	allowed_subject_id_types: list[str] = []
	max_validity_duration: str | None = None
	consent_method: str = "partner_signed"


# User-facing text for the Consent Manager's `{"error": code}` replies
# (consent-management otp_consent_service.py). Anything not listed — e.g. the
# OTP provider's wrong/expired-code reasons on verify — is surfaced as sent.
CM_ERROR_MESSAGES = {
	"otp_unavailable": "The OTP service is unavailable. Please try again later.",
	"otp_delivery_unavailable": "The OTP could not be delivered right now. Please try again later.",
	"otp_delivery_rejected": "The OTP could not be delivered. Please contact the administrator.",
	"subject_otp_limit_reached": "Too many OTPs have been sent to this farmer. Please try again later.",
	"resend_too_soon": "Please wait a minute before requesting another OTP.",
	"resend_limit_reached": "No more codes can be sent for this consent request.",
	"otp_invalid": "Incorrect code. Please try again.",
	"otp_expired": "This code has expired. Request a new code.",
	"too_many_attempts": "Too many incorrect attempts. Consent could not be verified.",
	"otp_failure_limit_reached": "Too many incorrect attempts. Consent could not be verified.",
	"not_found": "The consent request was not found.",
}


class CMRequestError(frappe.ValidationError):
	"""Raised when the Consent Manager returns a structured 4xx/5xx error code.

	`details` is what the reply says is left of the OTP limits; the API error envelope
	returns it as its `details`.
	"""

	def __init__(
		self, message: str, *, error_code: str = "", status_code: int = 400, details: dict | None = None
	):
		super().__init__(message)
		self.error_code = error_code
		self.status_code = status_code
		self.details = details


def otp_counts(cm_state) -> dict:
	"""The OTP limits left, as the Consent Manager reports them.

	Its attempts count is for the code last sent only, so what is shown is also held to the
	wrong codes left over all codes of the request.
	"""
	left = [cm_state.get(key) for key in ("otp_attempts_left", "otp_failures_left")]
	return {
		"otp_attempts_left": min((n for n in left if n is not None), default=None),
		"otp_failures_left": cm_state.get("otp_failures_left"),
		"otp_sends_left": cm_state.get("otp_sends_left"),
	}


# The composite refuses a query with `{"error": reason, "detail": ...}`, or answers 200 with
# `header.status` "rjct" and a `status_reason_code`.
AL_ERROR_MESSAGES = {
	"no_subject_consent": "The farmer's consent was not found or is no longer valid.",
	"consent_withdrawn": "The farmer has withdrawn this consent.",
	"subject_mismatch": "The consent does not belong to this farmer.",
	"purpose_mismatch": "The consent was given for a different purpose.",
	"no_scope_permitted": "The consent does not cover any of the requested data.",
	"consent_check_failed": "The consent could not be checked. Please try again later.",
}


class OpenG2PClient:
	"""Stateless: every call reads the cached settings and partner token."""

	def __init__(self):
		self.settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
		required = ("keycloak_url", "consent_manager_url", "composite_url", "partner_client_id", "partner_id")
		if not self.legacy_aggregation:
			required += ("composite_partner_id", "partner_kid", "partner_private_key", "use_case")
		missing = [
			f
			for f in required
			if not (
				self.settings.get_password(f, raise_exception=False)
				if f == "partner_private_key"
				else self.settings.get(f)
			)
		]
		if missing:
			frappe.log_error(
				f"A2C OpenG2P Settings is missing: {', '.join(missing)}",
				"OpenG2P Configuration",
				defer_insert=True,
			)
			frappe.throw(_("OpenG2P integration is not configured. Please contact the administrator."))

		self.session = requests.Session()
		# OpenG2P uses an internal CA ("OpenG2P Local CA"). When verifying, point
		# requests at the CA bundle that includes it (REQUESTS_CA_BUNDLE, else the
		# system bundle) rather than plain True, which would use certifi and fail.
		if self.settings.verify_ssl:
			self.session.verify = os.environ.get("REQUESTS_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt")
		else:
			self.session.verify = False
			requests.packages.urllib3.disable_warnings(
				requests.packages.urllib3.exceptions.InsecureRequestWarning
			)

	@property
	def legacy_aggregation(self) -> bool:
		"""True while farmer data still comes from the deprecated Aggregation Layer."""
		return self.settings.farmer_data_source == LEGACY_SOURCE

	# -------------------------------------------------------------------------
	# Internal helpers
	# -------------------------------------------------------------------------

	def _partner_token(self) -> str:
		cached = frappe.cache().get_value(TOKEN_CACHE_KEY)
		if cached:
			return cached

		s = self.settings
		data = {"grant_type": s.partner_grant_type or "client_credentials", "client_id": s.partner_client_id}
		client_secret = s.get_password("partner_client_secret", raise_exception=False)
		if client_secret:
			data["client_secret"] = client_secret
		if data["grant_type"] == "password":
			data["username"] = s.partner_username
			data["password"] = s.get_password("partner_password", raise_exception=False)

		url = f"{s.keycloak_url}/realms/{s.partner_realm or 'partner'}/protocol/openid-connect/token"
		try:
			response = self.session.post(url, data=data, timeout=TIMEOUT)
		except requests.exceptions.RequestException as e:
			frappe.log_error(f"Keycloak connection error: {e}", "OpenG2P Connection", defer_insert=True)
			frappe.throw(_("Unable to reach OpenG2P. Please try again later."))

		if not response.ok:
			# Keep the client id out of the client-facing error; log it server-side.
			frappe.log_error(
				f"Partner token request failed for client {s.partner_client_id}: "
				f"{response.status_code} {response.text[:500]}",
				"OpenG2P Authentication",
				defer_insert=True,
			)
			frappe.throw(_("Unable to authenticate with OpenG2P. Please try again later."))

		body = response.json()
		token = body["access_token"]
		# Expire our copy a little before Keycloak does, so a token is never sent
		# in its last seconds.
		ttl = max(int(body.get("expires_in") or 300) - 30, 30)
		frappe.cache().set_value(TOKEN_CACHE_KEY, token, expires_in_sec=ttl)
		return token

	def _request(
		self,
		method,
		url,
		*,
		token=None,
		json=None,
		headers=None,
		error_messages=None,
		attempt=0,
		authenticated=True,
		files=None,
		data=None,
	):
		"""Send one request and return the decoded JSON body.

		`token=None` means "use the partner token" (refreshed once on a 401); `authenticated=False`
		sends no bearer at all (the composite checks the message signature instead).
		Non-2xx replies are turned into frappe exceptions with a user-facing message.
		"""
		if frappe.cache().get_value("cb:openg2p") == "open":
			frappe.throw(
				_(
					"OpenG2P service is temporarily unavailable due to high error rates. Please try again later."
				)
			)

		use_partner_token = authenticated and token is None
		headers = dict(headers or {})
		if authenticated:
			bearer = self._partner_token() if use_partner_token else token
			headers["Authorization"] = f"Bearer {bearer}"

		try:
			response = self.session.request(
				method, url, json=json, data=data, files=files, headers=headers, timeout=TIMEOUT
			)
		except requests.exceptions.RequestException as e:
			if attempt < 2:
				time.sleep(0.5 * (2**attempt))
				return self._request(
					method,
					url,
					token=token,
					json=json,
					headers=headers,
					error_messages=error_messages,
					attempt=attempt + 1,
					authenticated=authenticated,
					files=files,
					data=data,
				)

			fails = int(frappe.cache().get_value("cb:openg2p_fails") or 0) + 1
			frappe.cache().set_value("cb:openg2p_fails", fails, expires_in_sec=60)
			if fails >= 3:
				frappe.cache().set_value("cb:openg2p", "open", expires_in_sec=60)

			frappe.log_error(
				f"OpenG2P connection error on {url}: {e}", "OpenG2P Connection", defer_insert=True
			)
			frappe.throw(_("Unable to reach OpenG2P. Please try again later."))

		if response.status_code == 401 and use_partner_token and attempt == 0:
			# Only refresh the cached partner token on a bare auth failure.
			# An application-level 401 (e.g. Consent Manager's `{"error": "otp_invalid"}`)
			# must not be retried, or one wrong OTP consumes two verification attempts.
			try:
				err_body = response.json()
			except ValueError:
				err_body = {}
			has_app_error = isinstance(err_body, dict) and bool(err_body.get("error"))
			if not has_app_error:
				frappe.cache().delete_value(TOKEN_CACHE_KEY)
				return self._request(
					method,
					url,
					json=json,
					headers=headers,
					error_messages=error_messages,
					attempt=1,
					files=files,
					data=data,
				)

		if response.ok:
			frappe.cache().delete_value("cb:openg2p_fails")
			return response.json() if response.content else {}

		oplog.log_error(
			"OpenG2P Error",
			f"OpenG2P returned {response.status_code} on {url}: {response.text[:1000]}",
		)
		try:
			body = response.json()
		except ValueError:
			body = {}
		code = (body.get("error") or body.get("detail") or "") if isinstance(body, dict) else ""
		if not isinstance(code, str):
			# FastAPI 422s carry a list of field errors in `detail`.
			code = ""

		status = response.status_code
		message = (error_messages or {}).get(code)
		if not message and code.startswith("request is '"):
			message = _("This consent request is no longer pending ({0}).").format(code[len("request is ") :])
		# A 403 that carries a reason (the Consent Manager's wrong-OTP reply) is surfaced below;
		# only a bare 401/403 means the caller itself was refused.
		if status in (401, 403) and not message and not code:
			frappe.throw(_("OpenG2P refused the request: not authorised."), frappe.PermissionError)
		if status == 404:
			frappe.throw(_(message or "Not found in OpenG2P."), frappe.DoesNotExistError)
		if status >= 500 and not message:
			frappe.throw(_("OpenG2P request could not be completed. Please try again later."))
		# 4xx with an application-level reason (wrong OTP, rate limits, consent refusals):
		# surface it so the caller sees actionable feedback.
		err_msg = _(message or code or "OpenG2P request could not be completed.")
		if error_messages is CM_ERROR_MESSAGES and code:
			counts = otp_counts(body)
			details = counts if any(n is not None for n in counts.values()) else None
			raise CMRequestError(err_msg, error_code=code, status_code=status, details=details)
		frappe.throw(err_msg)

	@staticmethod
	def _parse(model, body, what):
		try:
			return model.model_validate(body)
		except ValidationError as e:
			frappe.log_error(f"{what} response validation failed: {e!s}", "OpenG2P Error", defer_insert=True)
			frappe.throw(_("Invalid response from OpenG2P ({0}).").format(what))

	# -------------------------------------------------------------------------
	# Agent API — farmer lookup
	# -------------------------------------------------------------------------

	def find_farmer_by_farmer_id(self, farmer_id) -> dict | None:
		"""The registry's Fayda ID and name for a farmer id (FR-...); None if it has no such farmer.

		Searched with the staff service account: the caller is a bank reporting a loan, and
		what comes back is for matching our own records, never to be returned to it.
		"""
		if not (self.settings.agent_api_url and self.settings.get("farmer_register_id")):
			frappe.throw(_("OpenG2P integration is not configured. Please contact the administrator."))

		from oan_a2c.a2c_marketplace.registry_agents import _service_token

		body = self._request(
			"POST",
			f"{self.settings.agent_api_url}/register-data/search_in_a_register",
			token=_service_token(),
			json=_search_envelope(self.settings.get("farmer_register_id"), farmer_id),
			headers=_csrf_headers(),
		)
		header = body.get("response_header") or {}
		if str(header.get("response_status", "")).upper() == "ERROR":
			frappe.log_error(
				f"Registry search_in_a_register error {header.get('response_error_code')}: "
				f"{header.get('response_error_message')}",
				"OpenG2P Error",
				defer_insert=True,
			)
			frappe.throw(_("Farmer lookup failed."))

		# A search is a text match, so only the hit carrying exactly this farmer id counts.
		hits = (body.get("response_body") or {}).get("response_payload") or []
		match = next((h for h in hits if h.get("functional_record_id") == farmer_id), None)
		if not match:
			return None
		return {
			"fayda_id": _fayda_digits(match.get("foundational_id")) or None,
			"first_name": _display_value(match, "first_name"),
			"last_name": _display_value(match, "last_name"),
		}

	def lookup_beneficiary(self, national_id) -> dict:
		"""Find the farmer's registry record by their national (Fayda) ID or Farmer ID."""
		if not (self.settings.agent_api_url and self.settings.get("farmer_register_id")):
			frappe.throw(_("OpenG2P integration is not configured. Please contact the administrator."))

		from oan_a2c.a2c_marketplace.permissions import get_user_bank
		from oan_a2c.a2c_marketplace.registry_agents import _service_token

		# A user bound to a bank (a partner login) is not in the farmer registry as an agent, so
		# the staff service account searches for them. Everyone else searches with their own
		# sign-in, which the registry scopes to the farmers that agent may see.
		if get_user_bank(frappe.session.user):
			token = _service_token()
		else:
			auth_header = frappe.get_request_header("Authorization") or ""
			token = auth_header[7:] if auth_header.lower().startswith("bearer ") else ""
		if not token:
			frappe.throw(
				_("An agent sign-in is required to search the farmer registry."), frappe.PermissionError
			)

		# Per caller: the registry decides which agent sees which farmer, so one agent's hit
		# must not be served to another. Read only after the caller's registry sign-in is checked.
		cache_key = f"farmer_by_fayda:{frappe.session.user}:{national_id}"
		cached = frappe.cache().get_value(cache_key)
		if cached:
			return cached

		wanted = _fayda_digits(national_id)
		body = self._request(
			"POST",
			f"{self.settings.agent_api_url}/register-data/search_in_a_register",
			token=token,
			# The registry's search text indexes the bare foundational (Fayda) number, so a "FAN-" prefix is dropped.
			json=_search_envelope(self.settings.get("farmer_register_id"), wanted),
			headers=_csrf_headers(),
		)

		header = body.get("response_header") or {}
		if str(header.get("response_status", "")).upper() == "ERROR":
			error_message = header.get("response_error_message") or ""
			frappe.log_error(
				f"Registry search_in_a_register error {header.get('response_error_code')}: {error_message}",
				"OpenG2P Error",
				defer_insert=True,
			)
			frappe.throw(_(error_message or "Farmer lookup failed."))

		# A search is a text match, so only a hit whose ID is exactly this one counts.
		hits = (body.get("response_body") or {}).get("response_payload") or []
		id_field = "functional_record_id" if is_farmer_id(wanted) else "foundational_id"
		match = next((h for h in hits if _fayda_digits(h.get(id_field)) == wanted), None)
		if not match:
			frappe.throw(_("Farmer with ID '{0}' not found.").format(national_id), frappe.DoesNotExistError)
		payload = {
			"internal_record_id": match.get("internal_record_id"),
			"register_id": self.settings.get("farmer_register_id"),
			"record_name": match.get("record_name"),
			"phone": _mask_phone(_display_value(match, "primary_phone_number")),
			"image_url": match.get("record_image_url"),
			"location": _location(match, self.location_levels()),
		}

		farmer = self._parse(AgentLookupResult, payload, "lookup_beneficiary").model_dump()
		# Shorter than the picture link's own hour, so a cached hit never hands out a dead link.
		frappe.cache().set_value(cache_key, farmer, expires_in_sec=1800)
		return farmer

	def location_levels(self) -> list[str]:
		"""The search-hit fields compared for the out-of-area warning, broadest first (settings
		`location_levels`; the hierarchy differs per country). None configured: no warning."""
		configured = self.settings.get("location_levels") or ""
		return [level.strip() for level in configured.split(",") if level.strip()]

	def lookup_agent_location(self, da_id) -> dict:
		"""The Development Agent's work place in the DA registry, a name per location level.

		Feeds a warning only, so it never raises and never holds up the farmer search: one try
		with a short timeout, outside `_request`'s retries and circuit breaker, and {} on any
		failure. Cached for an hour, so a reassignment in the registry shows up the same day.
		"""
		base_url = self.settings.get("da_registry_api_url")
		register_id = self.settings.get("da_register_id")
		auth_header = frappe.get_request_header("Authorization") or ""
		token = auth_header[7:] if auth_header.lower().startswith("bearer ") else ""
		if not (base_url and register_id and da_id and token):
			return {}

		cache_key = f"da_location:{da_id}"
		cached = frappe.cache().get_value(cache_key)
		if cached is not None:
			return cached

		location = {}
		try:
			response = self.session.post(
				f"{base_url}/register-data/search_in_a_register",
				json=_search_envelope(register_id, da_id),
				headers={"Authorization": f"Bearer {token}", **_csrf_headers()},
				timeout=(3, 5),
			)
			response.raise_for_status()
			body = response.json()
			header = body.get("response_header") or {}
			if str(header.get("response_status", "")).upper() == "ERROR":
				raise ValueError(header.get("response_error_message") or header.get("response_error_code"))
			# search_text also matches names and phones, so only this DA-ID counts.
			hits = (body.get("response_body") or {}).get("response_payload") or []
			match = next((h for h in hits if h.get("functional_record_id") == da_id), None)
			if match:
				location = _location(match, self.location_levels())
			elif not frappe.cache().get_value(f"da_location_miss:{da_id}"):
				# Wrong register id or URL looks the same as an unknown DA, so say so once a day.
				frappe.cache().set_value(f"da_location_miss:{da_id}", 1, expires_in_sec=86400)
				frappe.log_error(
					f"DA registry has no record for {da_id}; check da_register_id and da_registry_api_url.",
					"OpenG2P Error",
					defer_insert=True,
				)
		except Exception as e:
			frappe.log_error(
				f"DA registry lookup for {da_id} failed: {e!s}", "OpenG2P Error", defer_insert=True
			)

		# A miss is retried after five minutes rather than an hour.
		frappe.cache().set_value(cache_key, location, expires_in_sec=3600 if location else 300)
		return location

	# -------------------------------------------------------------------------
	# Caller identity — bank partner pass-through vs. default a2c_service
	# -------------------------------------------------------------------------

	def _caller_bank(self) -> str | None:
		"""The A2C Participating Bank bound to the current user via User Permission, or None."""
		from oan_a2c.a2c_marketplace.permissions import get_user_bank

		return get_user_bank(frappe.session.user)

	@property
	def effective_partner_id(self) -> str:
		"""The Consent Manager / Aggregation partner ID for this request.

		Bank users (bound to a bank via User Permission) act under their own bank's
		`partner_id`. Non-bank users (DAs, ATI Helpdesk, farmers, admins) continue to
		use the configured `settings.partner_id` (`a2c_service`).
		"""
		bank = self._caller_bank()
		if not bank:
			return self.settings.partner_id
		partner_id = frappe.db.get_value("A2C Participating Bank", bank, "partner_id")
		if not partner_id:
			frappe.throw(
				_("Your bank is not linked to a partner ID in OpenG2P. Please contact the administrator."),
				frappe.PermissionError,
			)
		return partner_id

	def _partner_realm_token_from_request(self) -> str | None:
		"""Return the caller's Keycloak partner-realm JWT from Authorization: Bearer or cookie."""
		from oan_auth_service.api import iam_tokens
		from oan_auth_service.api.middleware import bearer_token
		from oan_auth_service.config import settings as auth_settings

		token = bearer_token()
		if not token and getattr(frappe, "request", None):
			for svc in auth_settings.iam_services():
				if svc.key == "partner" and svc.cookie_prefix:
					cookie = iam_tokens.cookie_name(iam_tokens.ACCESS_COOKIE, svc.cookie_prefix)
					token = frappe.request.cookies.get(cookie)
					if token:
						break
		if not token:
			return None

		expected_issuer = f"{self.settings.keycloak_url}/realms/{self.settings.partner_realm or 'partner'}"
		# Consent Manager performs the JWT signature verification; A2C only decodes
		# claims here to verify issuer and cross-check partner_id before forwarding.
		claims = iam_tokens.peek_claims(token)
		issuer = claims.get("iss")
		if isinstance(issuer, str) and issuer.rstrip("/") != expected_issuer.rstrip("/"):
			return None
		return token

	def _consent_token(self) -> str | None:
		"""Bearer token for Consent Manager / legacy Aggregation Layer calls.

		Returns `None` for non-bank users so `_request` uses the cached `a2c_service`
		partner token (with automatic refresh on bare 401). For bank users, forwards
		their own Keycloak partner-realm token and fails closed if none is present or
		if its `partner_id` claim disagrees with the bank's configured `partner_id`.
		"""
		if not self._caller_bank():
			return None
		token = self._partner_realm_token_from_request()
		if not token:
			frappe.throw(
				_("A partner sign-in is required to call the Consent Manager."),
				frappe.PermissionError,
			)

		from oan_auth_service.api import iam_tokens

		# Consent Manager verifies the JWT signature; A2C only decodes claims here
		# so doc.partner, sender_id, and the bindings cache key cannot diverge from
		# the partner the Consent Manager authenticates from the token.
		claims = iam_tokens.peek_claims(token)
		raw_claim = claims.get("partner_id")
		if isinstance(raw_claim, list):
			raw_claim = raw_claim[0] if len(raw_claim) == 1 else None
		token_partner_id = raw_claim.strip() if isinstance(raw_claim, str) and raw_claim.strip() else None
		bank_partner_id = self.effective_partner_id
		if token_partner_id != bank_partner_id:
			frappe.log_error(
				f"Bank partner_id mismatch for {frappe.session.user}: "
				f"bank={bank_partner_id!r}, token={token_partner_id!r}",
				"OpenG2P Partner Mismatch",
				defer_insert=True,
			)
			frappe.throw(
				_("Your sign-in token's partner ID does not match your bank's partner ID."),
				frappe.PermissionError,
			)
		return token

	# -------------------------------------------------------------------------
	# Consent Manager — OTP consent
	# -------------------------------------------------------------------------

	def _cm(self, path):
		return f"{self.settings.consent_manager_url}/consent/v1/partner-portal{path}"

	def default_purpose(self, bindings: list[dict] | None = None) -> str:
		"""Resolve the partner's purpose when the caller did not specify one.

		Uses the calling partner's own allowed purposes: returns the sole purpose if
		there is exactly one, asks the caller to choose when there are several, and
		fails closed when none are configured.
		"""
		source = self.get_bindings() if bindings is None else bindings
		purposes = list(dict.fromkeys(p for b in source for p in b.get("allowed_purposes") or []))
		if len(purposes) == 1:
			return purposes[0]
		if len(purposes) > 1:
			frappe.throw(_("Please select a consent reason."), frappe.ValidationError)
		frappe.throw(
			_("No consent purposes are configured for your partner. Please contact the administrator."),
			frappe.ValidationError,
		)

	def subject_id_type_for_partner(
		self,
		national_id,
		purpose: str,
		selected_scopes: dict[str, list[str]] | None = None,
		bindings: list[dict] | None = None,
	) -> str:
		"""Choose a subject ID type accepted by the calling partner's active bindings."""
		preferred = subject_id_type_for(national_id)
		source = self.get_bindings() if bindings is None else bindings
		active_bindings = [
			b
			for b in source
			if (not (b.get("allowed_purposes") or []) or purpose in b["allowed_purposes"])
			and b.get("allowed_data_scopes")
			and (selected_scopes is None or b["data_controller"] in selected_scopes)
		]
		restricted = [
			list(dict.fromkeys(b["allowed_subject_id_types"]))
			for b in active_bindings
			if b.get("allowed_subject_id_types")
		]
		if not restricted:
			return preferred
		allowed = [t for t in restricted[0] if all(t in r for r in restricted[1:])]
		if not allowed:
			frappe.throw(
				_("Your partner's policies do not share any allowed subject ID type."),
				frappe.ValidationError,
			)
		if preferred in allowed:
			return preferred
		if is_farmer_id(national_id):
			candidates = ("farmer_id",)
		else:
			candidates = ("fayda_fan", "fayda_fan_id", "fayda_fin", "fin", "uin", "national_id")
		for item in allowed:
			if item.lower() in candidates:
				return item
		frappe.throw(
			_("Subject ID type '{0}' is not allowed by your partner's policy (allowed: {1}).").format(
				preferred, ", ".join(allowed)
			),
			frappe.ValidationError,
		)

	def create_otp_request(
		self,
		national_id,
		*,
		purpose: str | None = None,
		selected_scopes: dict[str, list[str]] | None = None,
		validity_months: int | None = None,
	) -> dict:
		"""Raise a consent request with method "otp"; the CM sends the farmer a code.

		What is asked for comes from the partner's Consent Manager bindings: every binding
		that allows our purpose contributes its data controller and allowed scopes (all of
		them by default, or narrowed to `selected_scopes` when the caller specifies them).
		"""
		bindings = self.get_bindings()
		purpose = purpose or self.default_purpose(bindings)
		grants = self.otp_grants(purpose, selected_scopes)

		body = {
			"method": "otp",
			"subject_id": {
				"type": self.subject_id_type_for_partner(
					national_id, purpose, selected_scopes, bindings=bindings
				),
				"value": _fayda_digits(national_id),
			},
			"purpose": {"code": purpose},
			"grants": grants,
		}
		if validity_months is not None:
			valid_from = now_datetime()
			# Consent Manager measures policy max_validity_duration in 30-day months.
			valid_until = valid_from + timedelta(days=validity_months * 30)
			body["validity"] = {
				"valid_from": to_tz_aware_iso(valid_from),
				"valid_until": to_tz_aware_iso(valid_until),
			}
		result = self._request(
			"POST",
			self._cm("/consent-requests"),
			token=self._consent_token(),
			json=body,
			error_messages=CM_ERROR_MESSAGES,
		)
		return self._parse(CMConsentRequest, result, "create consent request").model_dump()

	def otp_grants(self, purpose: str, selected_scopes: dict[str, list[str]] | None = None) -> list[dict]:
		"""The grants an OTP consent request for `purpose` asks for."""
		grants = []
		for b in self.get_bindings():
			if purpose not in b["allowed_purposes"] or not b["allowed_data_scopes"]:
				continue
			if selected_scopes is not None:
				allowed = set(selected_scopes.get(b["data_controller"], ()))
				scopes = [s for s in b["allowed_data_scopes"] if s in allowed]
			else:
				scopes = b["allowed_data_scopes"]
			if scopes:
				grants.append({"data_controller": b["data_controller"], "data_scopes": scopes})
		if not grants:
			frappe.throw(
				_(
					"The Consent Manager allows no data scopes for purpose '{0}'. Please contact the administrator."
				).format(purpose)
			)

		return grants

	def verify_otp(self, request_id, otp) -> dict:
		"""Verify the farmer's code; a correct code grants the consent."""
		result = self._request(
			"POST",
			self._cm(f"/consent-requests/{request_id}/verify-otp"),
			token=self._consent_token(),
			json={"otp": str(otp)},
			error_messages=CM_ERROR_MESSAGES,
		)
		return self._parse(CMConsent, result, "verify OTP").model_dump()

	def cancel_consent_request(self, request_id) -> None:
		"""Close a pending consent request; its code stops working."""
		self._request(
			"POST",
			self._cm(f"/consent-requests/{request_id}/cancel"),
			token=self._consent_token(),
			error_messages=CM_ERROR_MESSAGES,
		)

	def resend_otp(self, request_id) -> dict:
		result = self._request(
			"POST",
			self._cm(f"/consent-requests/{request_id}/resend-otp"),
			token=self._consent_token(),
			error_messages=CM_ERROR_MESSAGES,
		)
		return self._parse(CMConsentRequest, result, "resend OTP").model_dump()

	def get_consent_request(self, request_id) -> dict:
		result = self._request(
			"GET",
			self._cm(f"/consent-requests/{request_id}"),
			token=self._consent_token(),
			error_messages=CM_ERROR_MESSAGES,
		)
		return self._parse(CMConsentRequest, result, "get consent request").model_dump()

	def get_bindings(self) -> list[dict]:
		"""What this partner may ask for: one binding per data controller, with its scopes and purposes."""
		cache_key = f"openg2p_partner_bindings:{self.effective_partner_id}"
		cached = frappe.cache().get_value(cache_key)
		if cached:
			return cached

		result = (
			self._request(
				"GET",
				self._cm("/bindings"),
				token=self._consent_token(),
				error_messages=CM_ERROR_MESSAGES,
			)
			or []
		)
		bindings = [self._parse(CMBinding, b, "bindings").model_dump() for b in result]
		frappe.cache().set_value(cache_key, bindings, expires_in_sec=3600)
		return bindings

	def upload_evidence(self, request_id, filename, content, content_type, kind="signed_form") -> dict:
		"""Attach a document (PDF, JPEG or PNG) to a pending consent request as evidence."""
		return self._request(
			"POST",
			self._cm(f"/consent-requests/{request_id}/evidence"),
			token=self._consent_token(),
			files={"file": (filename, content, content_type)},
			data={"kind": kind},
			error_messages=CM_ERROR_MESSAGES,
		)

	# -------------------------------------------------------------------------
	# Agri Stack composite — farmer data
	# -------------------------------------------------------------------------

	def fetch_farmer_profile(self, national_id, consent_id, purpose: str | None = None) -> dict:
		"""Query the composite use case under a granted consent; returns the response `message`
		(`sources` status per registry, `data` the mapped result).

		The envelope is signed with the partner's key (detached RS256 JWS over the canonical
		{header, message}); no bearer token is sent.

		With `farmer_data_source` set to the legacy Aggregation Layer the same shape is returned
		from the old API (deprecated, see legacy_aggregation.py)."""
		if self.legacy_aggregation:
			from .legacy_aggregation import fetch_farmer_profile

			return fetch_farmer_profile(
				self, _fayda_digits(national_id), consent_id, AL_ERROR_MESSAGES, purpose=purpose
			)

		# No per-bank signing key mechanism exists in A2C (only the global
		# A2C OpenG2P Settings keypair), so refuse to sign composite queries as
		# a2c_service for bank-owned consents. Dev and QA both currently run
		# Aggregation Layer (legacy), which forwards the bank user's bearer token.
		if self._caller_bank():
			frappe.throw(
				_("Per-bank signing keys are not configured for Agri Stack composite queries."),
				frappe.PermissionError,
			)

		header = {
			"version": "1.0.0",
			"message_id": str(uuid.uuid4()),
			"message_ts": to_tz_aware_iso(now_datetime()),
			"action": "query",
			"sender_id": self.settings.partner_id,
			"receiver_id": self.settings.composite_partner_id,
		}
		message = {
			"subject": {
				"type": subject_id_type_for(national_id),
				"value": _fayda_digits(national_id),
			},
			"parameters": {},
			"consent_id": consent_id,
		}

		def b64(data: bytes) -> str:
			return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

		def canonical(obj) -> bytes:
			return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()

		protected = b64(canonical({"alg": "RS256", "kid": self.settings.partner_kid}))
		rs256 = jwt.get_algorithm_by_name("RS256")
		signature = rs256.sign(
			f"{protected}.{b64(canonical({'header': header, 'message': message}))}".encode(),
			rs256.prepare_key(self.settings.get_password("partner_private_key")),
		)
		result = self._request(
			"POST",
			f"{self.settings.composite_url}/composite/v1/use-cases/{self.settings.use_case}/query",
			json={"signature": f"{protected}..{b64(signature)}", "header": header, "message": message},
			error_messages=AL_ERROR_MESSAGES,
			authenticated=False,
		)
		if result["header"]["status"] != "succ":
			frappe.throw(
				_("The farmer registries are unavailable right now. Please try again later.")
				+ f" ({result['header'].get('status_reason_code')})"
			)
		return result["message"]
