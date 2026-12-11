"""REST routing initialization for OAN A2C.

All routes are declared with `oan_auth_service.api.router.prefixed` / `rest`
and registered into Frappe's `API_URL_MAP` via `make_route_registrar`.
"""

import json
import os
from functools import lru_cache
from typing import Any

import frappe
from oan_auth_service.api.middleware import AUTH_JWT, register_namespace
from oan_auth_service.api.router import (
	NAMESPACE,
	make_route_registrar,
	prefixed,
	rest,
)
from oan_auth_service.api.router import (
	ensure_routes_registered as ensure_auth_routes,
)
from werkzeug.exceptions import HTTPException, MethodNotAllowed, NotFound
from werkzeug.wrappers import Request, Response

__all__ = [
	"NAMESPACE",
	"dispatch_rest_request",
	"ensure_routes_registered",
	"get_routes_spec",
	"is_guest_operation",
	"prefixed",
	"rest",
]

_LEGACY_RPC_API_KEY_PATHS = (
	"/api/method/oan_a2c.api.v1.webhook_consent_data.receive_consent_data",
	"/api/method/oan_a2c.api.v1.webhooks.lead_inbound",
)

_ROUTE_MODULES = [
	"oan_a2c.api.auth",
	"oan_a2c.api.v1.administrative_areas",
	"oan_a2c.api.v1.consent.consent",
	"oan_a2c.api.v1.dashboard",
	"oan_a2c.api.v1.farmer.applications",
	"oan_a2c.api.v1.farmer.catalog",
	"oan_a2c.api.v1.farmer.dashboard",
	"oan_a2c.api.v1.leads",
	"oan_a2c.api.v1.loan_applications",
	"oan_a2c.api.v1.seller.dashboard",
	"oan_a2c.api.v1.seller.loan_products",
	"oan_a2c.api.v1.seller.loan_stages",
	"oan_a2c.api.v1.seller.onboarding",
	"oan_a2c.api.v1.seller.taxonomy",
	"oan_a2c.api.v1.webhook_consent_data",
	"oan_a2c.api.v1.webhooks",
]

_register_a2c_routes = make_route_registrar(_ROUTE_MODULES, prefix=NAMESPACE)
_RPC_REGISTERED = False


def ensure_routes_registered() -> None:
	"""Import all A2C route modules and register them with `oan_auth_service`."""
	global _RPC_REGISTERED
	if "oan_a2c" not in frappe.get_installed_apps():
		return

	ensure_auth_routes()
	_register_a2c_routes()

	if not _RPC_REGISTERED:
		# Legacy RPC paths keep the JWT check they had before auth moved to oan_auth_service.
		register_namespace(
			prefix="/api/method/oan_a2c.",
			api_key_paths=list(_LEGACY_RPC_API_KEY_PATHS),
		)
		_RPC_REGISTERED = True


def _parse_request_data(request: Request) -> dict[str, Any]:
	"""Extract request payload from query params, form data, and JSON body."""
	data: dict[str, Any] = {}
	if request.args:
		data.update(request.args.to_dict(flat=True))
	if request.form:
		data.update(request.form.to_dict(flat=True))
	if request.content_type and "application/json" in request.content_type:
		raw_data = request.get_data()
		if raw_data:
			try:
				parsed_json = json.loads(raw_data)
				if isinstance(parsed_json, dict):
					data.update(parsed_json)
			except Exception:
				pass
	return data


def dispatch_rest_request(request: Request) -> Response:
	"""Match an incoming request against Frappe's API_URL_MAP and invoke its handler."""
	import frappe.api

	ensure_routes_registered()

	path = request.path
	if path.startswith("/v1/"):
		path = f"/api{path}"

	adapter = frappe.api.API_URL_MAP.bind_to_environ(request.environ)
	try:
		endpoint, path_args = adapter.match(path, method=request.method)
	except NotFound:
		frappe.local.response["http_status_code"] = 404
		return Response(
			json.dumps(
				{
					"status": "error",
					"message": f"Endpoint not found: {request.method} {request.path}",
					"code": "NOT_FOUND",
					"details": {},
				}
			),
			status=404,
			mimetype="application/json",
		)
	except MethodNotAllowed as e:
		frappe.local.response["http_status_code"] = 405
		return Response(
			json.dumps(
				{
					"status": "error",
					"message": f"Method {request.method} not allowed for {request.path}",
					"code": "METHOD_NOT_ALLOWED",
					"details": {"valid_methods": list(e.valid_methods or [])},
				}
			),
			status=405,
			mimetype="application/json",
		)

	# The middleware rejects anonymous callers on JWT paths; this is the backstop if a
	# path is ever left out of its registration.
	if getattr(endpoint, "_route", {}).get("auth") == AUTH_JWT and frappe.session.user == "Guest":
		raise frappe.AuthenticationError(frappe._("Authentication required"))

	params = _parse_request_data(request)
	params.pop("cmd", None)
	if not hasattr(frappe.local, "form_dict") or frappe.local.form_dict is None:
		frappe.local.form_dict = frappe._dict()
	frappe.local.form_dict.update(params)

	if not callable(endpoint):
		frappe.local.response["http_status_code"] = 404
		return Response(
			json.dumps(
				{
					"status": "error",
					"message": f"Endpoint not found: {request.method} {request.path}",
					"code": "NOT_FOUND",
					"details": {},
				}
			),
			status=404,
			mimetype="application/json",
		)

	try:
		result = endpoint(**path_args)
	except Exception as e:
		if isinstance(e, HTTPException):
			return e.get_response(request.environ)
		raise

	if isinstance(result, Response):
		return result

	status_code = (
		frappe.local.response.get("http_status_code") or frappe.response.get("http_status_code") or 200
	)
	return Response(
		json.dumps(result, default=str),
		status=status_code,
		mimetype="application/json",
	)


# ---------------------------------------------------------------------------
# OpenAPI spec helpers (used by schema/decorator enforcement tests)
# ---------------------------------------------------------------------------
GATEWAY_ONLY_SCHEMES = frozenset({"DashboardKeyAuth"})


def _get_spec_path() -> str:
	app_dir = frappe.get_app_path("oan_a2c")
	return os.path.abspath(os.path.join(app_dir, "..", "openapi", "openapi_v1.yaml"))


def _load_openapi_spec() -> dict:
	"""Load and parse openapi_v1.yaml into a dictionary."""
	spec_file = _get_spec_path()
	if spec_file and os.path.exists(spec_file):
		try:
			import yaml

			content = frappe.read_file(spec_file)
			if content:
				return yaml.safe_load(content) or {}
		except Exception as e:
			frappe.logger("oan_a2c").error(f"Failed to load openapi_v1.yaml: {e}")
	return {}


@lru_cache(maxsize=1)
def get_routes_spec() -> list[tuple[str, str, str]]:
	"""Load route definitions (METHOD, PATH, ENDPOINT) from openapi_v1.yaml."""
	routes: list[tuple[str, str, str]] = []
	spec = _load_openapi_spec()
	for path, methods in spec.get("paths", {}).items():
		for method, details in methods.items():
			if isinstance(details, dict) and "x-legacy-rpc-method" in details:
				routes.append((method.upper(), path, details["x-legacy-rpc-method"]))
	return routes


def is_guest_operation(details: dict) -> bool:
	"""True when the platform must let an operation through without a user."""
	sec = details.get("security")
	if sec is None:
		return False
	return all(set(requirement) <= GATEWAY_ONLY_SCHEMES for requirement in sec)
