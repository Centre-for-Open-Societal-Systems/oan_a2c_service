import frappe
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import api_doc, handle_api_errors, require_permission, success_response

from oan_a2c.a2c_marketplace.permissions import bank_scoped
from oan_a2c.a2c_marketplace.stats_cache import get_dashboard_stats

route = prefixed("/api")

_APPLICATION_COUNTERS = (
	"total_applications",
	"total_applicants",
	"pending_applications",
	"stage_counts",
)


def _strip_application_counters(entry: dict) -> dict:
	return {k: v for k, v in entry.items() if k not in _APPLICATION_COUNTERS}


def _strip_application_stats(payload: dict) -> dict:
	result = dict(payload)
	if isinstance(result.get("stats"), dict):
		result["stats"] = _strip_application_counters(result["stats"])
	if isinstance(result.get("by_bank"), list):
		result["by_bank"] = [_strip_application_counters(row) for row in result["by_bank"]]
	return result


@route(
	"/v1/banks/me/dashboard/stats",
	methods=("GET",),
	summary="Get the bank's dashboard metrics",
	tier="bank-partner-standard",
)
@handle_api_errors
@api_doc(summary="Get the bank's dashboard metrics", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "read")
@bank_scoped(require_bank=False)
def get_stats(bank: str | None = None):
	# bank=None (unbound admin) => {"stats": totals, "by_bank": [...]};
	# a bank code => {"stats": <that bank>}. Both cache-first.
	payload = get_dashboard_stats(bank)
	if not frappe.has_permission("A2C Loan Application", "read"):
		payload = _strip_application_stats(payload)
	return success_response(data=payload)
