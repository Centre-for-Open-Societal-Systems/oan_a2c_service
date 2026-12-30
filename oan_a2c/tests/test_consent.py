import json
import unittest
from unittest.mock import MagicMock, patch

import frappe

from oan_a2c.a2c_marketplace.lead_status import ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT
from oan_a2c.api.v1.consent.consent import (
	LEAD_REJECTED_MESSAGE,
	get_consent_allowed_fields,
	request_otp,
	resend_otp,
	search_farmer,
	submit_consent,
	verify_otp,
)
from oan_a2c.tests.api_case import ApiTestCase, composite_message, set_column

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
	def test_request_otp_forwards_specific_selection_options(self, MockClient):
		mock_instance = MockClient.return_value
		mock_instance.lookup_beneficiary.return_value = {"internal_record_id": "REC-36"}
		mock_instance.settings.partner_id = "DB-PARTNER-001"
		mock_instance.get_bindings.return_value = [
			{
				"data_controller": "farmer-reg",
				"allowed_purposes": ["loan_origination", "subsidy"],
				"allowed_data_scopes": ["first_name", "last_name"],
				"max_validity_duration": "P180D",
			},
			{
				"data_controller": "land-reg",
				"allowed_purposes": ["loan_origination", "subsidy"],
				"allowed_data_scopes": ["parcel_id"],
				"max_validity_duration": "P365D",
			},
		]
		mock_instance.create_otp_request.return_value = {
			"id": "MOCK-TXN-SEL",
			"otp_channel": "091****1111",
			"otp_expires_at": None,
			"purpose": {"code": "subsidy"},
			"grants": [{"data_scopes": ["first_name"]}],
		}

		res = request_otp(
			lead_id="TEST-LEAD-CONSENT",
			fayda_id="FAYDA-123",
			consent_type="specific",
			consent_reason_id=2,
			validity_months=6,
			allowed_data_field_ids=[1, 3],
		)
		self.assertEqual(res.get("status"), "success")
		mock_instance.create_otp_request.assert_called_once_with(
			"FAYDA-123",
			purpose="subsidy",
			selected_scopes={"farmer-reg": ["first_name"], "land-reg": ["parcel_id"]},
			validity_months=6,
		)
		self.assertEqual(
			self._get_consent_values(res["data"]["consent_request"], "consent_type").get("consent_type"),
			"specific",
		)

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_request_otp_forwards_baseline_without_field_ids(self, MockClient):
		mock_instance = MockClient.return_value
		mock_instance.lookup_beneficiary.return_value = {"internal_record_id": "REC-36"}
		mock_instance.settings.partner_id = "DB-PARTNER-001"
		mock_instance.get_bindings.return_value = [
			{
				"data_controller": "farmer-reg",
				"allowed_purposes": ["loan_origination"],
				"allowed_data_scopes": ["first_name"],
				"max_validity_duration": "P365D",
			}
		]
		mock_instance.create_otp_request.return_value = {
			"id": "MOCK-TXN-BASE",
			"otp_channel": "091****1111",
			"otp_expires_at": None,
			"purpose": {"code": "loan_origination"},
			"grants": [{"data_scopes": ["first_name"]}],
		}

		res = request_otp(
			lead_id="TEST-LEAD-CONSENT",
			fayda_id="FAYDA-123",
			consent_type="baseline",
			consent_reason_id=1,
			validity_months=12,
		)
		self.assertEqual(res.get("status"), "success")
		mock_instance.create_otp_request.assert_called_once_with(
			"FAYDA-123",
			purpose="loan_origination",
			validity_months=12,
		)
		self.assertEqual(
			self._get_consent_values(res["data"]["consent_request"], "consent_type").get("consent_type"),
			"baseline",
		)

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_request_otp_rejects_invalid_selection_combinations(self, MockClient):
		mock_instance = MockClient.return_value
		mock_instance.lookup_beneficiary.return_value = {"internal_record_id": "REC-36"}
		mock_instance.settings.partner_id = "DB-PARTNER-001"
		mock_instance.settings.purpose_code = "loan_origination"
		mock_instance.get_bindings.return_value = [
			{
				"data_controller": "farmer-reg",
				"allowed_purposes": ["loan_origination"],
				"allowed_data_scopes": ["first_name"],
				"max_validity_duration": "P180D",
			},
			{
				"data_controller": "land-reg",
				"allowed_purposes": ["subsidy"],
				"allowed_data_scopes": ["parcel_id"],
				"max_validity_duration": "P365D",
			},
		]

		invalid_cases = [
			{"consent_type": "specific", "allowed_data_field_ids": []},
			{"consent_type": "specific"},
			{"consent_type": "baseline", "allowed_data_field_ids": [1]},
			{"consent_type": "specific", "consent_reason_id": 99, "allowed_data_field_ids": [1]},
			{"consent_type": "specific", "allowed_data_field_ids": [99]},
			{"consent_type": "specific", "consent_reason_id": 1, "allowed_data_field_ids": [2]},
			{
				"consent_type": "specific",
				"consent_reason_id": 1,
				"allowed_data_field_ids": [1],
				"validity_months": 12,
			},
		]
		for extra in invalid_cases:
			with self.subTest(extra=extra):
				frappe.cache.delete_keys("oan_auth:user:oan_a2c.api.v1.consent.consent.")
				res = request_otp(lead_id="TEST-LEAD-CONSENT", fayda_id="FAYDA-123", **extra)
				self.assertEqual(res.get("status"), "error")
				self.assertEqual(res.get("code"), "VALIDATION_ERROR")
		mock_instance.create_otp_request.assert_not_called()

	def test_openg2p_client_create_otp_request_payload_shape(self):
		from datetime import datetime

		from oan_a2c.api.v1.consent.openg2p_client import OpenG2PClient

		client = OpenG2PClient.__new__(OpenG2PClient)
		client.settings = MagicMock(subject_id_type="FAYDA_FAN", purpose_code="loan_origination")
		client.get_bindings = MagicMock(
			return_value=[
				{
					"data_controller": "farmer-reg",
					"allowed_purposes": ["loan_origination"],
					"allowed_data_scopes": ["first_name", "last_name"],
				},
				{
					"data_controller": "land-reg",
					"allowed_purposes": ["loan_origination"],
					"allowed_data_scopes": ["parcel_id"],
				},
			]
		)
		client._request = MagicMock(
			return_value={
				"id": "CR-1",
				"status": "pending",
				"subject_id": {"type": "FAYDA_FAN", "value": "123456"},
				"purpose": {"code": "loan_origination"},
				"grants": [{"data_controller": "farmer-reg", "data_scopes": ["first_name"]}],
			}
		)

		client.create_otp_request(
			"FAN-123456",
			purpose="loan_origination",
			selected_scopes={"farmer-reg": ["first_name"]},
			validity_months=6,
		)

		_, kwargs = client._request.call_args
		sent_body = kwargs["json"]
		self.assertEqual(
			sent_body["grants"],
			[{"data_controller": "farmer-reg", "data_scopes": ["first_name"]}],
		)
		self.assertEqual(sent_body["purpose"], {"code": "loan_origination"})
		valid_from = datetime.fromisoformat(sent_body["validity"]["valid_from"])
		valid_until = datetime.fromisoformat(sent_body["validity"]["valid_until"])
		self.assertEqual((valid_until - valid_from).days, 180)
		self.assertTrue(valid_from.tzinfo is not None)

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_get_consent_allowed_fields_includes_purposes_and_max_validity(self, MockClient):
		MockClient.return_value.get_bindings.return_value = [
			{
				"data_controller": "farmer-reg",
				"allowed_purposes": ["loan_origination"],
				"allowed_data_scopes": ["first_name"],
				"max_validity_duration": "P180D",
			}
		]
		res = get_consent_allowed_fields()
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(
			res.get("data"),
			[
				{
					"id": 1,
					"name": "first_name",
					"data_controller": "farmer-reg",
					"allowed_purposes": ["loan_origination"],
					"max_validity_duration": "P180D",
				}
			],
		)

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_request_otp_allowed_until_lead_is_terminal(self, MockClient):
		"""An assigned lead, or one on a loan still in progress, can be asked for consent again."""
		for status in (ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT, "Loan In Review", "Loan Approved"):
			with self.subTest(status=status):
				self._set_lead_status(status)
				try:
					response = self._setup_request_otp(MockClient.return_value)
				finally:
					self._set_lead_status("Active")

				self.assertEqual(response.get("status"), "success")
				frappe.delete_doc(
					"A2C Consent Request",
					response["data"]["consent_request"],
					ignore_permissions=True,
					force=True,
				)

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_request_otp_refused_on_terminal_loan(self, MockClient):
		"""A disbursed or rejected loan, or a Duplicate lead, settles the lead: no new consent
		request. A rejected lead has its own message, see test_request_otp_refused_on_rejected_lead."""
		for status in ("Duplicate", "Loan Disbursed", "Loan Rejected"):
			with self.subTest(status=status):
				self._set_lead_status(status)
				try:
					response = self._setup_request_otp(MockClient.return_value)
				finally:
					self._set_lead_status("Active")

				self.assertEqual(response.get("status"), "error")
				self.assertEqual(response.get("code"), "VALIDATION_ERROR")
				self.assertIn(f"already {status}", response.get("message", ""))
		MockClient.return_value.create_otp_request.assert_not_called()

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
		self.assertEqual(verify_response.get("data", {}).get("status"), "Approved")

		vals = self._get_consent_values(consent_name, "status", "otp_verified_at", "openg2p_consent_id")
		self.assertEqual(vals.get("status"), "Approved")
		self.assertIsNotNone(vals.get("otp_verified_at"))
		self.assertEqual(vals.get("openg2p_consent_id"), "MOCK-G2P-CONS-001")

		# 2. Test Submit Consent step
		mock_instance.fetch_farmer_profile.return_value = composite_message(
			"FAYDA-123", "Test", "Farmer", "+251911123456"
		)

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
		self.assertIsNotNone(submit_response.get("data", {}).get("lead_status"))

		vals_after_submit = self._get_consent_values(consent_name, "status", "validity_from", "validity_to")
		self.assertEqual(vals_after_submit.get("status"), "Approved")
		self.assertIsNotNone(vals_after_submit.get("validity_from"))
		self.assertIsNotNone(vals_after_submit.get("validity_to"))


class TestConsentResourceRoutes(ApiTestCase):
	"""End-to-end HTTP tests for the /v1/consent/requests* resource routes."""

	_lead_seq = 0

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.conf.secret_key = "test_secret_key"
		type(self)._lead_seq += 1
		self.admin = self.make_user("consent_routes_admin@example.com", ["A2C Administrator"])
		self.lead = frappe.get_doc(
			{"doctype": "A2C Lead", "phone_number": f"+2519111234{self._lead_seq:02d}", "status": "Active"}
		).insert(ignore_permissions=True)
		frappe.cache.delete_keys("oan_auth:user:oan_a2c.api.v1.consent.consent.")

	def _mock_client_otp(self, mock_instance):
		mock_instance.lookup_beneficiary.return_value = {"internal_record_id": "REC-36"}
		mock_instance.settings.partner_id = "DB-PARTNER-001"
		mock_instance.create_otp_request.return_value = {
			"id": "MOCK-TXN-ROUTE-1",
			"otp_channel": "091****1111",
			"otp_expires_at": None,
			"purpose": {"code": "AGRI_LOAN"},
			"grants": [{"data_scopes": ["farmer_personal_details"]}],
		}

	def _create_pending_consent(self, mock_instance):
		self._mock_client_otp(mock_instance)
		status, body = self.api(
			"POST",
			"/api/v1/consent/requests",
			user=self.admin,
			json={"lead_id": self.lead.name, "fayda_id": "FAYDA-ROUTE-1"},
		)
		self.assertEqual(status, 200)
		self.assertEqual(body.get("status"), "success")
		return body["data"]["consent_request"]

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_create_consent_request_success_and_error(self, MockClient):
		self._mock_client_otp(MockClient.return_value)

		status, body = self.api(
			"POST",
			"/api/v1/consent/requests",
			user=self.admin,
			json={"lead_id": self.lead.name, "fayda_id": "FAYDA-ROUTE-1"},
		)
		self.assertEqual(status, 200)
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data", {}).get("transaction_id"), "MOCK-TXN-ROUTE-1")
		self.assertTrue(body.get("data", {}).get("consent_request"))

		status, err_body = self.api(
			"POST",
			"/api/v1/consent/requests",
			user=self.admin,
			json={"lead_id": "NO-SUCH-LEAD", "fayda_id": "FAYDA-ROUTE-1"},
		)
		self.assertEqual(status, 404)
		self.assertEqual(err_body.get("status"), "error")
		self.assertEqual(err_body.get("code"), "NOT_FOUND")

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_get_consent_request_success_and_error(self, MockClient):
		cr_name = self._create_pending_consent(MockClient.return_value)

		status, body = self.api("GET", f"/api/v1/consent/requests/{cr_name}", user=self.admin)
		self.assertEqual(status, 200)
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data", {}).get("consent_request"), cr_name)
		self.assertEqual(body.get("data", {}).get("status"), "Pending OTP")
		self.assertEqual(body.get("data", {}).get("next_step"), "verify_otp")
		self.assertEqual(body.get("data", {}).get("lead_id"), self.lead.name)

		status, err_body = self.api("GET", "/api/v1/consent/requests/NO-SUCH-CONSENT", user=self.admin)
		self.assertEqual(status, 404)
		self.assertEqual(err_body.get("status"), "error")
		self.assertEqual(err_body.get("code"), "NOT_FOUND")

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_verify_consent_otp_success_and_error(self, MockClient):
		mock_instance = MockClient.return_value
		cr_name = self._create_pending_consent(mock_instance)
		mock_instance.verify_otp.return_value = {
			"consent_id": "MOCK-G2P-CONS-ROUTE",
			"valid_from": "2026-01-01T00:00:00Z",
			"valid_until": "2026-12-27T00:00:00Z",
		}

		status, body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/verify-otp",
			user=self.admin,
			json={"otp_code": "123456"},
		)
		self.assertEqual(status, 200)
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data", {}).get("status"), "Approved")
		self.assertEqual(body.get("data", {}).get("openg2p_consent_id"), "MOCK-G2P-CONS-ROUTE")

		# Verifying again after Approved must return an error envelope, not wrapped success
		status, err_body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/verify-otp",
			user=self.admin,
			json={"otp_code": "123456"},
		)
		self.assertEqual(status, 400)
		self.assertEqual(err_body.get("status"), "error")
		self.assertEqual(err_body.get("code"), "VALIDATION_ERROR")

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_resend_consent_otp_success_and_error(self, MockClient):
		mock_instance = MockClient.return_value
		cr_name = self._create_pending_consent(mock_instance)
		mock_instance.resend_otp.return_value = {
			"otp_channel": "091****1111",
			"otp_expires_at": None,
		}

		status, body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/resend-otp",
			user=self.admin,
			json={},
		)
		self.assertEqual(status, 200)
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data", {}).get("consent_request"), cr_name)
		self.assertEqual(body.get("data", {}).get("masked_phone"), "091****1111")

		status, err_body = self.api(
			"POST",
			"/api/v1/consent/requests/NO-SUCH-CONSENT/resend-otp",
			user=self.admin,
			json={},
		)
		self.assertEqual(status, 404)
		self.assertEqual(err_body.get("status"), "error")
		self.assertEqual(err_body.get("code"), "NOT_FOUND")

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_fetch_consent_farmer_data_success_and_error(self, MockClient):
		mock_instance = MockClient.return_value
		cr_name = self._create_pending_consent(mock_instance)

		# Fetching before OTP verification must return an error envelope
		status, err_body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/farmer-data",
			user=self.admin,
			json={},
		)
		self.assertEqual(status, 400)
		self.assertEqual(err_body.get("status"), "error")
		self.assertEqual(err_body.get("code"), "VALIDATION_ERROR")

		mock_instance.verify_otp.return_value = {
			"consent_id": "MOCK-G2P-CONS-ROUTE",
			"valid_from": "2026-01-01T00:00:00Z",
			"valid_until": "2026-12-27T00:00:00Z",
		}
		v_status, _ = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/verify-otp",
			user=self.admin,
			json={"otp_code": "123456"},
		)
		self.assertEqual(v_status, 200)

		mock_instance.fetch_farmer_profile.return_value = composite_message(
			"FAYDA-ROUTE-1", "Route", "Farmer", "+251911123457"
		)

		status, body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/farmer-data",
			user=self.admin,
			json={},
		)
		self.assertEqual(status, 200)
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data", {}).get("consent_request"), cr_name)
		self.assertEqual(body.get("data", {}).get("status"), "Approved")
		self.assertIsNotNone(body.get("data", {}).get("consent_receipt"))

	@patch("oan_a2c.api.v1.consent.consent.OpenG2PClient")
	def test_upload_consent_evidence_success_and_validation(self, MockClient):
		mock_instance = MockClient.return_value
		cr_name = self._create_pending_consent(mock_instance)
		mock_instance.upload_evidence.return_value = {"id": "EV-1", "kind": "signed_form"}

		status, body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/evidence",
			user=self.admin,
			json={"filename": "consent.pdf", "content_base64": PDF_B64, "kind": "signed_form"},
		)
		self.assertEqual(status, 200)
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data", {}).get("id"), "EV-1")

		# Invalid base64 -> 400
		status, err_body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/evidence",
			user=self.admin,
			json={"filename": "consent.pdf", "content_base64": "not-valid-base64!!!"},
		)
		self.assertEqual(status, 400)
		self.assertEqual(err_body.get("status"), "error")

		# Non-PDF/JPEG/PNG -> 400
		import base64

		txt_b64 = base64.b64encode(b"plain text").decode()
		status, err_body = self.api(
			"POST",
			f"/api/v1/consent/requests/{cr_name}/evidence",
			user=self.admin,
			json={"filename": "notes.txt", "content_base64": txt_b64},
		)
		self.assertEqual(status, 400)
		self.assertEqual(err_body.get("status"), "error")


class TestConsentParsingAndRegistryView(unittest.TestCase):
	def test_bene360_tolerant_on_optional_fields_and_strict_on_required(self):
		from oan_a2c.api.v1.consent.bene360 import extract_farmer_id, extract_profile_fields

		msg = {
			"sources": {"farmer": {"status": "ok"}},
			"data": {
				"farmer": {
					"record": {
						"farmer_personal_details": {
							"demographic_info": {
								"name": {"given_name": "Abebe", "surname": "Bekele"},
								"phone_number": "+251911223344",
							},
							"member_identifier": [{"identifier_type": "UIN", "identifier_value": "123456"}],
						},
						"farm_details": [{"land_size": "2.5", "measurement": "hectare"}],
					}
				}
			},
		}
		self.assertIsNone(extract_farmer_id(msg))
		fields = extract_profile_fields(msg)
		self.assertEqual(fields["first_name"], "Abebe")
		self.assertEqual(fields["last_name"], "Bekele")
		self.assertEqual(fields["phone_number"], "+251911223344")
		self.assertEqual(fields["fayda_id"], "123456")

		# Missing UIN still raises
		msg_no_uin = {
			"data": {
				"farmer": {
					"record": {
						"farmer_personal_details": {
							"demographic_info": {"name": {"given_name": "Abebe"}},
							"member_identifier": [],
						}
					}
				}
			}
		}
		with self.assertRaises(ValueError):
			extract_profile_fields(msg_no_uin)
