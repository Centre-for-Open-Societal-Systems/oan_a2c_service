"""Legacy Aggregation Layer (oan-aggregation-api) as a farmer data source.

DEPRECATED: used only while `A2C OpenG2P Settings.farmer_data_source` is
"Aggregation Layer (legacy)". The Agri Stack composite is the default. To retire this
path, delete this module, the `farmer_data_source` field and the
one `if` in `OpenG2PClient.fetch_farmer_profile`.

The Aggregation Layer answers a beneficiary360 tree; the rest of A2C reads the
composite `message` (`{"sources": ..., "data": ...}`), so the reply is converted here
with the same converter the `migrate_legacy_beneficiary360_to_composite` patch uses.
"""

import frappe
from frappe import _

from oan_a2c.patches.migrate_legacy_beneficiary360_to_composite import _convert_legacy_to_composite


def fetch_farmer_profile(
	client, national_digits, consent_id, error_messages, purpose: str | None = None
) -> dict:
	"""Query the Aggregation Layer under a granted consent; returns a composite-shaped `message`."""
	settings = client.settings
	body = {
		"header": {"sender_id": client.effective_partner_id, "receiver_id": "aggregation-layer"},
		"message": {
			"transaction_id": frappe.generate_hash(length=20),
			"search_request": [
				{
					"reference_id": frappe.generate_hash(length=20),
					"search_criteria": {
						"query_type": "beneficiary360",
						"query": {
							"@context": "https://schemas.openg2p.org/beneficiary360/v1/context.jsonld",
							"foundationalId": national_digits,
							"timeframe": settings.timeframe or "Timeframe-Medium",
							"sections": ["REGISTRIES"],
						},
						"purpose": {"code": purpose or settings.purpose_code or "loan_origination"},
						"authorize": {"consent_id": consent_id},
					},
				}
			],
		},
	}
	result = client._request(
		"POST",
		f"{settings.composite_url}/dci/registry/sync/search",
		token=client._consent_token(),
		json=body,
		error_messages=error_messages,
	)

	header = result.get("header") or {}
	search_response = ((result.get("message") or {}).get("search_response") or [{}])[0]
	if header.get("status") != "succ" or search_response.get("status") not in (None, "succ"):
		frappe.log_error(
			f"Aggregation Layer rejected the search: {header.get('status_reason_code')} "
			f"{header.get('status_reason_message')}",
			"OpenG2P Error",
			defer_insert=True,
		)
		frappe.throw(_("The farmer registries are unavailable right now. Please try again later."))

	records = (search_response.get("data") or {}).get("reg_records") or []
	message = _convert_legacy_to_composite(records[0]) if records else None
	if message is None or not message["data"]["farmer"]["record"]:
		frappe.throw(_("No registry data was returned for this farmer."), frappe.DoesNotExistError)
	return message
