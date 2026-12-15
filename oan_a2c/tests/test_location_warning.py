"""The farmer search warns a Development Agent when the farmer lives outside their area."""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from oan_a2c.api.v1.consent.consent import _location_warning, search_farmer
from oan_a2c.api.v1.consent.openg2p_client import OpenG2PClient

DA_ID = "DA-0000000001"


def _place(woreda=None, kebele=None):
	return {"woreda_name": woreda, "kebele_name": kebele}


def _da_hit(da_id, kebele):
	return {
		"functional_record_id": da_id,
		"display_fields": [
			{"field_name": "woreda_name", "value": "Banja"},
			{"field_name": "kebele_name", "value": kebele},
		],
	}


class TestLocationWarning(IntegrationTestCase):
	def test_warns_on_a_different_kebele_or_the_same_name_in_another_woreda(self):
		farmer = _place("Banja", "Barie")
		self.assertIsNone(_location_warning(farmer, _place("banja", " Barie ")))
		self.assertIsNotNone(_location_warning(farmer, _place("Banja", "Adi Hageray")))
		self.assertIsNotNone(_location_warning(farmer, _place("Dangila", "Barie")))

	def test_no_warning_without_a_kebele_name_on_both_sides(self):
		self.assertIsNone(_location_warning(_place("Banja", None), _place("Banja", "Barie")))
		self.assertIsNone(_location_warning(_place("Banja", "Barie"), {}))

	def test_lookup_uses_only_this_das_hit_and_survives_a_registry_failure(self):
		frappe.cache().delete_keys("da_location")
		client = OpenG2PClient.__new__(OpenG2PClient)
		client.settings = frappe._dict(
			da_registry_api_url="https://da-registry.example",
			da_register_id="da-reg",
			location_levels="woreda_name,kebele_name",
		)
		client.session = MagicMock()
		header = "oan_a2c.api.v1.consent.openg2p_client.frappe.get_request_header"

		client.session.post.return_value.json.return_value = {
			"response_header": {"response_status": "SUCCESS"},
			"response_body": {
				"response_payload": [_da_hit("DA-0000000002", "Other"), _da_hit(DA_ID, "Barie")]
			},
		}
		with patch(header, return_value="Bearer tok"):
			self.assertEqual(client.lookup_agent_location(DA_ID), _place("Banja", "Barie"))

			frappe.cache().delete_keys("da_location")
			client.session.post.side_effect = ConnectionError("down")
			self.assertEqual(client.lookup_agent_location(DA_ID), {})
		frappe.cache().delete_keys("da_location")

	def test_search_warns_a_da_in_another_kebele_but_still_returns_the_farmer(self):
		frappe.set_user("Administrator")
		previous = frappe.db.get_value("User", "Administrator", "da_registry_id")
		frappe.db.set_value("User", "Administrator", "da_registry_id", DA_ID)
		try:
			with patch("oan_a2c.api.v1.consent.consent.OpenG2PClient") as MockClient:
				MockClient.return_value.lookup_beneficiary.return_value = {
					"internal_record_id": "REC-1",
					"record_name": "Abebe Kebede",
					"eligible": True,
					"location": _place("Banja", "Barie"),
				}
				MockClient.return_value.lookup_agent_location.return_value = _place("Banja", "Adi Hageray")
				response = search_farmer(fayda_id="9000231463429881")
		finally:
			frappe.db.set_value("User", "Administrator", "da_registry_id", previous)

		self.assertEqual(response["status"], "success", response)
		data = response["data"]
		self.assertEqual(data["farmer"]["name"], "Abebe Kebede")
		self.assertEqual(data["location_warning"]["agent_location"], _place("Banja", "Adi Hageray"))
