import frappe
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import api_doc, require_permission

from oan_a2c.a2c_marketplace.permissions import bank_scoped
from oan_a2c.a2c_marketplace.stats_cache import get_dashboard_stats
from oan_a2c.api.utils import handle_api_errors, success_response

route = prefixed("/api")


@route("/v1/banks/me/dashboard/stats", methods=("GET",), summary="Get the bank's dashboard metrics")
@handle_api_errors
@api_doc(summary="Get the bank's dashboard metrics", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "read")
@bank_scoped(require_bank=False)
def get_stats(bank: str | None = None):
	# bank=None (unbound admin) => {"stats": totals, "by_bank": [...]};
	# a bank code => {"stats": <that bank>}. Both cache-first.
	return success_response(data=get_dashboard_stats(bank))
