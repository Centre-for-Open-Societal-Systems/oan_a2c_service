import json
import unittest
from unittest.mock import MagicMock, patch

import frappe

from oan_a2c.api.v1.consent.consent import (
	LEAD_REJECTED_MESSAGE,
	request_otp,
	resend_otp,
	search_farmer,
	submit_consent,
	verify_otp,
)
from oan_a2c.tests.api_case import set_column

PDF_B64 = "JVBERi0xLjQKJcOkw7zDtsOfCjIgMCBvYmoKPDwvTGVuZ3RoIDMgMCBSL0ZpbHRlci9GbGF0ZURlY29kZT4+CnN0cmVhbQp4nDPQM1Qo5ypUMFAwALJMLU31jBQsTAz1LBSKk_NTizjzS_NKYtPzKgDs8Qh4CmVuZHN0cmVhbQplbmRvYmoKCjMgMCBvYmoKNTEKZW5kb2JqCgo0IDAgb2JqCjw8L1R5cGUvUGFnZS9NZWRpYUJveFswIDAgNTk1LjI4IDg0MS44OV0vUGFyZW50IDUgMCBSL1Jlc291cmNlczw8L1Byb2NTZXRbL1BERiAvVGV4dCAvSW1hZ2VCIC9JbWFnZUMgL0ltYWdlSV0+Pi9Db250ZW50cyAyIDAgUj4+CmVuZG9iagoKNSAwIG9iago8PC9UeXBlL1BhZ2VzL0NvdW50IDEvS2lkc1s0IDAgUl0+PgplbmRvYmoKCjYgMCBvYmoKPDwvVHlwZS9DYXRhbG9nL1BhZ2VzIDUgMCBSPj4KZW5kb2JqCgoxIDAgb2JqCjw8L1Byb2R1Y2VyKGNhaXJvIDEuMTYuMCAoaHR0cHM6Ly9jYWlyb2dyYXBoaWNzLm9yZykpL0NyZWF0b3IoWEV2aW5jZSBEb2N1bWVudCBWaWV3ZXIgMy4zNi4wKS9DcmVhdGlvbkRhdGUoRDoyMDIwMTExNzExMTIwM1opPj4KZW5kb2JqCgp4cmVmCjAgNwowMDAwMDAwMDAwIDY1NTM1IGYgCjAwMDAwMDA0MDYgMDAwMDAgbiAKMDAwMDAwMDAxNSAwMDAwMCBuIAowMDAwMDAwMTM4IDAwMDAwIG4gCjAwMDAwMDAxNTkgMDAwMDAgbiAKMDAwMDAwMDI5NCAwMDAwMCBuIAowMDAwMDAwMzUyIDAwMDAwIG4gCnRyYWlsZXIKPDwvU2l6ZSA3L1Jvb3QgNiAwIFIvSW5mbyAxIDAgUj4+CnN0YXJ0eHJlZgo1NDIKJSVFT0YK"


class TestConsentAPI(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		frappe.db.delete(
			"A2C Consent Request", {"reference_doctype": "A2C Lead", "reference_name": "TEST-LEAD-CONSENT"}
		)
		frappe.db.delete("A2C Lead", {"name": "TEST-LEAD-CONSENT"})
		frappe.db.commit()

	def setUp(self):
		# The OpenG2P client is mocked in every test, and `fayda_id` flows through as a
		# plain string, so the consent code never reads a Farmer / Consent Partner Config
		# record. We deliberately do NOT create those DocTypes here: inserting a DocType
		# issues a CREATE TABLE (DDL), which Frappe forbids inside the per-test
		# transaction (ImplicitCommitError) — it only "worked" on databases where a
		# previous run had already left the tables behind.

		# Create Lead for testing consent
		if not frappe.db.exists("A2C Lead", "TEST-LEAD-CONSENT"):
			lead = frappe.get_doc(
				{"doctype": "A2C Lead", "phone_number": "+251911123456", "status": "Active"}
			)
			lead.insert(ignore_permissions=True)
			set_column("A2C Lead", "name", "TEST-LEAD-CONSENT", name=lead.name)
			frappe.db.commit()

		frappe.conf.secret_key = "test_secret_key"
		# request_otp / resend_otp allow 5 calls a minute per user; give each test a fresh
		# budget so the order and number of calls in other tests cannot trip the limit.
		frappe.cache.delete_keys("oan_auth:user:oan_a2c.api.v1.consent.consent.")

	def tearDown(self):
		frappe.db.delete(
			"A2C Consent Request", {"reference_doctype": "A2C Lead", "reference_name": "TEST-LEAD-CONSENT"}
		)
		frappe.db.commit()

	def _get_consent_values(self, name, *fields):
		"""Helper: fetch consent request fields directly from DB to avoid child-table load."""
		result = frappe.db.get_value("A2C Consent Request", name, list(fields), as_dict=True)
		return result or {}

	def _setup_request_otp(self, mock_instance):
		mock_instance.lookup_beneficiary.return_value = {"internal_record_id": "REC-36"}
		mock_instance.settings.partner_id = "DB-PARTNER-001"
		mock_instance.create_otp_request.return_value = {
			"id": "MOCK-TXN-999",
			"otp_channel": "091****1111",
			"otp_expires_at": None,
			"purpose": {"code": "AGRI_LOAN"},
			"grants": [{"data_scopes": ["farmer_personal_details"]}],
		}

		response = request_otp(lead_id="TEST-LEAD-CONSENT", fayda_id="FAYDA-123")
		return response

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_request_otp(self, MockClient):
		# Mock the OpenG2P responses
		mock_instance = MockClient.return_value
		response = self._setup_request_otp(mock_instance)

		self.assertEqual(response.get("status"), "success")
		self.assertEqual(response.get("data", {}).get("transaction_id"), "MOCK-TXN-999")

		# Verify document was created using direct DB query
		consent_name = response.get("data", {}).get("consent_request")
		vals = self._get_consent_values(
			consent_name,
			"farmer_fayda_id",
			"status",
			"otp_transaction_id",
			"reference_doctype",
			"reference_name",
		)
		self.assertEqual(vals.get("farmer_fayda_id"), "FAYDA-123")
		self.assertEqual(vals.get("status"), "Pending OTP")
		self.assertEqual(vals.get("otp_transaction_id"), "MOCK-TXN-999")
		self.assertEqual(vals.get("reference_doctype"), "A2C Lead")
		self.assertEqual(vals.get("reference_name"), "TEST-LEAD-CONSENT")

		# request_otp also refreshes the lead's "latest attempt" cache.
		self.assertEqual(frappe.db.get_value("A2C Lead", "TEST-LEAD-CONSENT", "consent_id"), consent_name)

		return consent_name

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_request_otp_rejected_once_lead_verified(self, MockClient):
		"""A2C-561: a verified (or later) lead takes no new consent request. Rejected
		has its own message (A2C-571), see test_request_otp_refused_on_rejected_lead."""
		for status in ("Verified", "Processed", "Granted"):
			with self.subTest(status=status):
				frappe.db.set_value("A2C Lead", "TEST-LEAD-CONSENT", "status", status, update_modified=False)
				try:
					response = self._setup_request_otp(MockClient.return_value)
				finally:
					frappe.db.set_value(
						"A2C Lead", "TEST-LEAD-CONSENT", "status", "Active", update_modified=False
					)

				self.assertEqual(response.get("status"), "error")
				self.assertEqual(response.get("code"), "VALIDATION_ERROR")
				self.assertIn(f"already {status}", response.get("message", ""))
		MockClient.return_value.create_otp_request.assert_not_called()
		self.assertFalse(
			frappe.db.exists(
				"A2C Consent Request",
				{"reference_doctype": "A2C Lead", "reference_name": "TEST-LEAD-CONSENT"},
			)
		)

	def _set_lead_status(self, status):
		frappe.db.set_value("A2C Lead", "TEST-LEAD-CONSENT", "status", status, update_modified=False)

	def _assert_lead_rejected_error(self, response):
		self.assertEqual(response.get("status"), "error")
		self.assertEqual(response.get("code"), "VALIDATION_ERROR")
		self.assertEqual(response.get("message"), LEAD_REJECTED_MESSAGE)

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_search_farmer_on_active_lead_returns_name(self, MockClient):
		"""A2C-571: the lookup on a lead that is not rejected still works."""
		MockClient.return_value.lookup_beneficiary.return_value = {
			"internal_record_id": "REC-36",
			"record_name": "Test Farmer",
		}
		response = search_farmer(lead_id="TEST-LEAD-CONSENT", fayda_id="FAYDA-123")

		self.assertEqual(response.get("status"), "success")
		self.assertEqual(response["data"]["farmer"]["name"], "Test Farmer")
		MockClient.return_value.lookup_beneficiary.assert_called_once_with("FAYDA-123")

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_search_farmer_refused_on_rejected_lead(self, MockClient):
		"""A2C-571: a rejected lead cannot be used to look up a farmer's name."""
		self._set_lead_status("Rejected")
		try:
			response = search_farmer(lead_id="TEST-LEAD-CONSENT", fayda_id="FAYDA-123")
		finally:
			self._set_lead_status("Active")

		self._assert_lead_rejected_error(response)
		self.assertNotIn("data", response)
		MockClient.return_value.lookup_beneficiary.assert_not_called()

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_request_otp_refused_on_rejected_lead(self, MockClient):
		self._set_lead_status("Rejected")
		try:
			response = self._setup_request_otp(MockClient.return_value)
		finally:
			self._set_lead_status("Active")

		self._assert_lead_rejected_error(response)
		MockClient.return_value.create_otp_request.assert_not_called()
		self.assertFalse(
			frappe.db.exists(
				"A2C Consent Request",
				{"reference_doctype": "A2C Lead", "reference_name": "TEST-LEAD-CONSENT"},
			)
		)

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_otp_steps_refused_once_lead_rejected(self, MockClient):
		"""A2C-571: a lead rejected while its consent is pending OTP takes no further
		consent step: verify, resend and submit are all refused."""
		mock_instance = MockClient.return_value
		consent_name = self._setup_request_otp(mock_instance)["data"]["consent_request"]
		# request_otp's notifications can leave messages behind (e.g. "Please setup
		# default outgoing Email Account" on a site with none, as in CI); the error
		# envelope joins everything in message_log, so start the next calls clean.
		frappe.clear_messages()

		self._set_lead_status("Rejected")
		try:
			responses = {
				"verify_otp": verify_otp(
					lead_id="TEST-LEAD-CONSENT", consent_request=consent_name, otp_code="123456"
				),
				"resend_otp": resend_otp(lead_id="TEST-LEAD-CONSENT", consent_request=consent_name),
				"submit_consent": submit_consent(
					consent_request=consent_name,
					consent_type="specific",
					consent_form_filename="signed_consent.pdf",
					consent_form_base64=PDF_B64,
				),
			}
		finally:
			self._set_lead_status("Active")

		for step, response in responses.items():
			with self.subTest(step=step):
				self._assert_lead_rejected_error(response)
		mock_instance.verify_otp.assert_not_called()
		mock_instance.resend_otp.assert_not_called()
		mock_instance.fetch_beneficiary360.assert_not_called()
		self.assertEqual(self._get_consent_values(consent_name, "status").get("status"), "Pending OTP")

	@patch("oan_a2c.api.v1.consent.consent.frappe.get_roles")
	def test_request_otp_without_lead_fails_for_dev_agent(self, mock_get_roles):
		mock_get_roles.return_value = ["A2C Development Agent"]
		response = request_otp(fayda_id="FAYDA-123")
		self.assertEqual(response.get("status"), "error")
		self.assertEqual(response.get("code"), "VALIDATION_ERROR")
		self.assertIn("lead_id is required", response.get("message", "").lower())

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_verify_and_submit_consent(self, MockClient):
		mock_instance = MockClient.return_value

		# Create doc and send OTP first
		response = self._setup_request_otp(mock_instance)
		consent_name = response.get("data", {}).get("consent_request")

		mock_instance.verify_otp.return_value = {
			"consent_id": "MOCK-G2P-CONS-001",
			"valid_from": "2026-01-01T00:00:00Z",
			"valid_until": "2026-12-27T00:00:00Z",
		}

		# 1. Test OTP verification step
		verify_response = verify_otp(
			lead_id="TEST-LEAD-CONSENT", consent_request=consent_name, otp_code="123456"
		)
		self.assertEqual(verify_response.get("status"), "success")
		self.assertEqual(verify_response.get("data", {}).get("status"), "OTP Verified")

		vals = self._get_consent_values(consent_name, "status", "otp_verified_at", "openg2p_consent_id")
		self.assertEqual(vals.get("status"), "OTP Verified")
		self.assertIsNotNone(vals.get("otp_verified_at"))
		self.assertEqual(vals.get("openg2p_consent_id"), "MOCK-G2P-CONS-001")

		# 2. Test Submit Consent step
		mock_instance.fetch_beneficiary360.return_value = {
			"beneficiary": {"foundationalId": "FAYDA-123"},
			"registries": [
				{
					"registryCode": "FARMER_REGISTRY",
					"registers": [
						{
							"attributes": {
								"farmer_personal_details": {
									"demographic_info": {
										"name": {"given_name": "Test", "surname": "Farmer"},
										"phone_number": "+251911123456",
									}
								}
							}
						}
					],
				}
			],
		}

		frappe.clear_messages()
		submit_response = submit_consent(
			lead_id="TEST-LEAD-CONSENT",
			consent_request=consent_name,
			consent_type="specific",
			consent_form_filename="signed_consent.pdf",
			consent_form_base64=PDF_B64,
		)

		try:
			self.assertEqual(submit_response.get("status"), "success")
		except AssertionError:
			error_logs = frappe.get_all(
				"Error Log", fields=["method", "error"], order_by="creation desc", limit=1
			)
			if error_logs:
				print("\n--- LATEST FRAPPE ERROR LOG ---")
				print(error_logs[0].error)
				print("-------------------------------\n")
			raise
		self.assertEqual(submit_response.get("data", {}).get("status"), "Approved")
		self.assertEqual(submit_response.get("data", {}).get("openg2p_consent_id"), "MOCK-G2P-CONS-001")
		self.assertIsNotNone(submit_response.get("data", {}).get("consent_receipt"))

		vals_after_submit = self._get_consent_values(consent_name, "status", "validity_from", "validity_to")
		self.assertEqual(vals_after_submit.get("status"), "Approved")
		self.assertIsNotNone(vals_after_submit.get("validity_from"))
		self.assertIsNotNone(vals_after_submit.get("validity_to"))
