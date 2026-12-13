"""Farmer registry search returns only a masked phone and the photo, cached per caller."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from oan_a2c.api.v1.consent.openg2p_client import OpenG2PClient, _mask_phone

FAYDA_ID = "9000231463429881"
HEADER = "oan_a2c.api.v1.consent.openg2p_client.frappe.get_request_header"


def _hit(phone="+251910000123", image="https://garage.example/photo?sig=abc"):
	return {
		"internal_record_id": "REC-1",
		"foundational_id": FAYDA_ID,
		"record_name": "Abebe Kebede",
		"record_image_url": image,
		"display_fields": [
			{"field_name": "first_name", "value": "Abebe"},
			{"field_name": "primary_phone_number", "value": phone},
			{"field_name": "birth_date", "value": "1993-02-15"},
		],
	}


def _registry_reply(*hits):
	return {
		"response_header": {"response_status": "SUCCESS"},
		"response_body": {"response_payload": list(hits)},
	}


def _client():
	client = OpenG2PClient.__new__(OpenG2PClient)
	client.settings = frappe._dict(agent_api_url="https://staff-farmer.example", farmer_register_id="reg-1")
	return client


class TestFarmerLookup(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self._clear_cache()

	def tearDown(self):
		frappe.set_user("Administrator")
		self._clear_cache()

	def _clear_cache(self):
		frappe.cache().delete_keys("farmer_by_fayda:")

	def test_mask_phone_keeps_country_code_and_last_digits(self):
		self.assertEqual(_mask_phone("+251910000123"), "+251******123")
		self.assertEqual(_mask_phone("0910000123"), "*******123")
		self.assertEqual(_mask_phone("12345"), "***45")
		self.assertIsNone(_mask_phone(None))
		self.assertIsNone(_mask_phone(""))

	def test_returns_masked_phone_and_photo_only(self):
		client = _client()
		with (
			patch(HEADER, return_value="Bearer tok"),
			patch.object(client, "_request", return_value=_registry_reply(_hit())),
		):
			farmer = client.lookup_beneficiary(FAYDA_ID)

		self.assertEqual(farmer["phone"], "+251******123")
		self.assertEqual(farmer["image_url"], "https://garage.example/photo?sig=abc")
		self.assertNotIn("profile", farmer)
		self.assertNotIn("0000123", str(farmer))
		self.assertNotIn("1993-02-15", str(farmer))

	def test_record_without_a_photo_has_no_image_url(self):
		client = _client()
		with (
			patch(HEADER, return_value="Bearer tok"),
			patch.object(client, "_request", return_value=_registry_reply(_hit(image=None))),
		):
			farmer = client.lookup_beneficiary(FAYDA_ID)

		self.assertIsNone(farmer["image_url"])

	def test_cache_is_per_caller(self):
		client = _client()
		with (
			patch(HEADER, return_value="Bearer tok"),
			patch.object(client, "_request", return_value=_registry_reply(_hit())) as request,
		):
			client.lookup_beneficiary(FAYDA_ID)
			client.lookup_beneficiary(FAYDA_ID)
			self.assertEqual(request.call_count, 1)

			frappe.set_user("Guest")
			client.lookup_beneficiary(FAYDA_ID)
			self.assertEqual(request.call_count, 2)

	def test_cached_hit_is_not_served_without_a_registry_sign_in(self):
		client = _client()
		with (
			patch(HEADER, return_value="Bearer tok"),
			patch.object(client, "_request", return_value=_registry_reply(_hit())),
		):
			client.lookup_beneficiary(FAYDA_ID)

		with patch(HEADER, return_value=""), self.assertRaises(frappe.PermissionError):
			client.lookup_beneficiary(FAYDA_ID)
