import frappe
from frappe.model.document import Document

# Filters for a consent the farmer's data was fetched under. A consent is Approved
# when the Consent Manager grants it (OTP verified); the registry data is fetched
# as a separate step. Anything that needs the farmer's data gates on both.
CONSENT_WITH_DATA = {"status": "Approved", "data_fetched_at": ["is", "set"]}


def has_farmer_data(consent_request) -> bool:
	"""True when `consent_request` is approved and the farmer's data was fetched under it."""
	return bool(
		consent_request
		and frappe.db.exists("A2C Consent Request", {"name": consent_request, **CONSENT_WITH_DATA})
	)


class A2CConsentRequest(Document):
	pass
