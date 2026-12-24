"""REST routing initialization for OAN A2C.

All routes are declared with `oan_auth_service.api.router.prefixed` / `rest`
and registered into Frappe's `API_URL_MAP` via `make_route_registrar`.
"""

import frappe
from oan_auth_service.api.router import (
	NAMESPACE,
	make_route_registrar,
	prefixed,
	rest,
)
from oan_auth_service.api.router import (
	ensure_routes_registered as ensure_auth_routes,
)

__all__ = [
	"NAMESPACE",
	"ensure_routes_registered",
	"prefixed",
	"rest",
]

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
	"oan_a2c.api.v1.webhook_loan_status",
	"oan_a2c.api.v1.webhooks",
]

_register_a2c_routes = make_route_registrar(_ROUTE_MODULES, prefix=NAMESPACE)


def ensure_routes_registered() -> None:
	"""Import all A2C route modules and register them with `oan_auth_service`."""
	if "oan_a2c" not in frappe.get_installed_apps():
		return

	ensure_auth_routes()
	_register_a2c_routes()
