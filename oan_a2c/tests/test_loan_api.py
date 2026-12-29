import unittest
from unittest.mock import patch

import frappe

from oan_a2c.api.utils import get_workflow_initial_state
from oan_a2c.api.v1.loan_applications import (
	create_loan_application,
	delete_supporting_document,
	download_supporting_document,
	get_all_loans,
	get_basic_profile,
	get_full_profile,
	get_loan_summary,
	get_supporting_documents,
	update_basic_profile,
	update_loan_status,
	update_loan_step,
)
from oan_a2c.tests.api_case import ApiTestCase, composite_message, force_delete_loan, set_column


class TestLoansV1API(ApiTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		# Leftovers from runs made before these tests rolled back.
		for stale in frappe.get_all(  # bank-scope-exempt: test cleanup, all banks
			"A2C Loan Application",
			or_filters={"lead_id": "TEST_LEAD_999", "first_name": "API_TEST_FARMER"},
			pluck="name",
		):
			force_delete_loan(stale)
		frappe.db.delete("A2C Farmer Profile", {"phone_number": "+251999888777"})
		frappe.db.delete("A2C Lead", {"name": "TEST_LEAD_999"})
		frappe.db.delete(
			"A2C Consent Request", {"reference_doctype": "A2C Lead", "reference_name": "TEST_LEAD_999"}
		)

		if not frappe.db.exists("A2C Participating Bank", "Test Bank"):
			bank_doc = frappe.get_doc(
				{
					"doctype": "A2C Participating Bank",
					"registered_city": "Test City",
					"bank_name": "Test Bank Name",
					"bank_code": "TEST_BANK_999",
					"status": "In Review",
					"entity_type": "Commercial Bank",
					"registered_email": "testbank@test.com",
					"registered_phone": "+251911000000",
					"registered_region": "Addis Ababa",
					"registered_country": "Ethiopia",
					"kyc_document": "/private/files/test_kyc.pdf",
					"gro_name": "Test GRO",
					"ops_name": "Test Ops",
				}
			)
			bank_doc.insert(ignore_permissions=True)
			set_column("A2C Participating Bank", "name", "Test Bank", name=bank_doc.name)
			set_column("A2C Loan Status Stage", "bank", "Test Bank", bank=bank_doc.name)

		from oan_a2c.patches.create_lead_loan_workflows import _seed_default_stages

		# The patch commits when it finishes, which would keep every row below.
		with patch.object(frappe.db, "commit"):
			_seed_default_stages()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")

		# Create Lead
		if not frappe.db.exists("A2C Lead", "TEST_LEAD_999"):
			lead = frappe.get_doc(
				{
					"doctype": "A2C Lead",
					"phone_number": "+251999888777",
					"lead_source": "Agent Entry",
					"status": "Verified",
				}
			)
			lead.insert(ignore_permissions=True)
			set_column("A2C Lead", "name", "TEST_LEAD_999", name=lead.name)
		else:
			# Reset workflow_state too: a Completed/Rejected loan moves the lead through the
			# workflow, and the next transition reads workflow_state first.
			frappe.db.set_value(
				"A2C Lead", "TEST_LEAD_999", {"status": "Verified", "workflow_state": "Verified"}
			)

		# Create Farmer Profile and link to Lead
		if not frappe.db.get_value("A2C Lead", "TEST_LEAD_999", "farmer_profile"):
			farmer = frappe.get_doc(
				{
					"doctype": "A2C Farmer Profile",
					"first_name": "API_TEST_FARMER",
					"last_name": "Test",
					"phone_number": "+251999888777",
					"region": "Addis Ababa",
					"woreda": "Gulele",
					"lead_id": "TEST_LEAD_999",
				}
			)
			farmer.insert(ignore_permissions=True)
			frappe.db.set_value("A2C Lead", "TEST_LEAD_999", "farmer_profile", farmer.name)

		farmer_profile_name = frappe.db.get_value("A2C Lead", "TEST_LEAD_999", "farmer_profile")

		if not frappe.db.exists(
			"A2C Consent Request",
			{"reference_doctype": "A2C Lead", "reference_name": "TEST_LEAD_999"},
		):
			consent = frappe.get_doc(
				{
					"doctype": "A2C Consent Request",
					"farmer": "API_TEST_FARMER Test",
					"farmer_fayda_id": "123456789",
					"partner": "Test Partner",
					"reference_doctype": "A2C Lead",
					"reference_name": "TEST_LEAD_999",
					"status": "Approved",
					"data_fetched_at": frappe.utils.now_datetime(),
					"otp_verified_at": "2026-06-11 12:00:00",
					"consent_receipt": "{'signed': true}",
					"websub_delivered_at": "2026-06-11 13:00:00",
					"consent_type": "Personal Data Sharing",
					"purpose": "Loan Credit Risk Analysis",
					"validity_from": "2026-06-11",
					"validity_to": "2027-06-11",
					"requested_data_fields": [
						{"field_name": "Phone Number", "field_value": "+251999888777"},
						{"field_name": "Location", "field_value": "Addis Ababa"},
					],
				}
			)
			consent.insert(ignore_permissions=True)
			frappe.db.set_value("A2C Farmer Profile", farmer_profile_name, "consent_id", consent.name)

		doc = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"first_name": "API_TEST_FARMER",
				"last_name": "Test",
				"phone_number": "+251999888777",
				"loan_amount": 5000,
				"requested_amount": 5000,
				"bank": "Test Bank",
				"loan_type": "Input Loan",
				"status": "Draft",
				"region": "Addis Ababa",
				"woreda": "Gulele",
				"lead_id": "TEST_LEAD_999",
				"farmer_profile": farmer_profile_name,
			}
		)
		doc.insert(ignore_permissions=True)
		self.app_id = doc.name

	def tearDown(self):
		super().tearDown()
		if hasattr(self, "app_id") and frappe.db.exists("A2C Loan Application", self.app_id):
			force_delete_loan(self.app_id)
		frappe.db.delete(
			"A2C Consent Request", {"reference_doctype": "A2C Lead", "reference_name": "TEST_LEAD_999"}
		)

		# Reset response state to avoid test pollution
		if getattr(frappe.local, "response", None):
			frappe.local.response.type = None
			frappe.local.response.filename = None
			frappe.local.response.filecontent = None
			frappe.local.response.display_content_as = None

	def test_1_get_loan_summary(self):
		res = get_loan_summary()
		self.assertEqual(res["status"], "success")
		self.assertIn("data", res)
		self.assertIn("total", res["data"])
		self.assertIn("tab_counts", res["data"])
		self.assertEqual(res["data"]["tab_counts"]["all"], res["data"]["total"])
		self.assertIn("my", res["data"]["tab_counts"])
		self.assertIn("unassigned", res["data"]["tab_counts"])

	def test_1a_loan_summary_zero_fills_every_visible_stage(self):
		"""`stages` is the contract the bank and agent KPI cards read.

		They key on stage names directly, so stages are zero-filled from the
		caller's visible stage set to ensure empty stages still render as 0.
		"""
		data = get_loan_summary()["data"]

		self.assertNotIn("by_status", data)
		self.assertIn("stages", data)
		self.assertIn("Draft", data["stages"])
		for stage, count in data["stages"].items():
			self.assertIsInstance(count, int, f"{stage} is not a count")

		self.assertEqual(sum(data["stages"].values()), data["total"])

	def test_1b_workflow_helpers(self):
		self.assertEqual(get_workflow_initial_state("A2C Loan Application"), "Draft")

	def test_2_get_all_loans(self):
		res = get_all_loans(status="Draft", page_size=10)
		self.assertEqual(res["status"], "success")
		self.assertTrue(len(res["data"]) > 0)
		self.assertIn("pagination", res)
		self.assertEqual(res["pagination"]["limit"], 10)
		self.assertEqual(res["pagination"]["page"], 1)
		found = False
		for r in res["data"]:
			if r["application_id"] == self.app_id:
				found = True
				self.assertEqual(r["lead_id"], "TEST_LEAD_999")
				self.assertEqual(r["step"], 1)
		self.assertTrue(found)

		# Test filtering by lead_id
		res_lead = get_all_loans(lead_id="TEST_LEAD_999")
		self.assertEqual(res_lead["status"], "success")
		self.assertTrue(len(res_lead["data"]) > 0)
		for r in res_lead["data"]:
			self.assertEqual(r["lead_id"], "TEST_LEAD_999")

		# Test filtering by search_query (phone number)
		res_phone = get_all_loans(search_query="+251999888777")
		self.assertEqual(res_phone["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_phone["data"]))

		# Test filtering by search_query (first name)
		res_name = get_all_loans(search_query="API_TEST_FARMER")
		self.assertEqual(res_name["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_name["data"]))

		# Test filtering by loan_officer (assignee)
		frappe.db.set_value("A2C Loan Application", self.app_id, "loan_officer", "Administrator")
		res_officer = get_all_loans(loan_officer="Administrator")
		self.assertEqual(res_officer["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_officer["data"]))

		# The same loan must NOT appear when filtering for unassigned loans
		res_unassigned = get_all_loans(loan_officer="unassigned")
		self.assertEqual(res_unassigned["status"], "success")
		self.assertFalse(any(r["application_id"] == self.app_id for r in res_unassigned["data"]))

	def test_2f_list_over_http_needs_a_token_and_returns_the_envelope(self):
		status, _body = self.api("GET", "/api/v1/loan-applications")
		self.assertEqual(status, 401)

		admin = self.make_user("api_loan_admin@example.com", ["A2C Administrator"])
		status, body = self.api(
			"GET", "/api/v1/loan-applications", user=admin, query={"lead_id": "TEST_LEAD_999"}
		)
		self.assertEqual(status, 200)
		self.assertEqual(body["status"], "success")
		self.assertEqual([r["application_id"] for r in body["data"]], [self.app_id])

		status, body = self.api(
			"GET", "/api/v1/loan-applications", user=admin, query={"status": "NO-SUCH-STAGE"}
		)
		self.assertEqual(status, 400)
		self.assertEqual(body["code"], "VALIDATION_ERROR")

	def test_2g_creation_month_is_set_on_insert_and_backfilled(self):
		from oan_a2c.patches.backfill_loan_application_creation_month import execute

		creation, month = frappe.db.get_value(
			"A2C Loan Application", self.app_id, ["creation", "creation_month"]
		)
		self.assertEqual(month, frappe.utils.get_first_day(creation))

		set_column("A2C Loan Application", "creation_month", None, name=self.app_id)
		self.assertIsNone(frappe.db.get_value("A2C Loan Application", self.app_id, "creation_month"))
		execute()
		self.assertEqual(
			frappe.db.get_value("A2C Loan Application", self.app_id, "creation_month"),
			frappe.utils.get_first_day(creation),
		)

	def test_2a_get_all_loans_returns_applicant_and_location(self):
		"""The list has to carry the columns every dashboard renders.

		first_name/last_name were searchable but not selected, and `location` was
		selected but is not a field on the doctype -- Frappe drops an unknown field
		from the SELECT silently, so both the applicant and the location column had
		nothing behind them and rendered a dash on every row.
		"""
		res = get_all_loans(lead_id="TEST_LEAD_999")
		self.assertEqual(res["status"], "success")

		row = next(r for r in res["data"] if r["application_id"] == self.app_id)
		self.assertEqual(row["first_name"], "API_TEST_FARMER")
		self.assertEqual(row["last_name"], "Test")
		self.assertEqual(row["region"], "Addis Ababa")
		self.assertEqual(row["woreda"], "Gulele")
		self.assertIn("stage_label", row)
		self.assertNotIn("location", row)

	def test_2b_get_all_loans_location_filter(self):
		"""Location filters on the real hierarchy fields, prefix-matched and ANDed."""
		res = get_all_loans(region="Addis")
		self.assertEqual(res["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res["data"]))

		res_woreda = get_all_loans(region="Addis", woreda="Gulele")
		self.assertEqual(res_woreda["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_woreda["data"]))

		# Both levels are ANDed, so a mismatched woreda excludes the row rather than
		# widening the result.
		res_miss = get_all_loans(region="Addis", woreda="Nowhere")
		self.assertEqual(res_miss["status"], "success")
		self.assertFalse(any(r["application_id"] == self.app_id for r in res_miss["data"]))

	def test_2c_get_all_loans_farmer_and_fayda_id_search(self):
		"""`get_all_loans` filters by farmer_id/fayda_id and `search_query` matches both without mutating farmer_id."""
		frappe.db.set_value(
			"A2C Loan Application",
			self.app_id,
			{"farmer_id": "FRM-TEST-001", "fayda_id": "FAYDA-TEST-999"},
		)

		res_farmer = get_all_loans(farmer_id="FRM-TEST")
		self.assertEqual(res_farmer["status"], "success")
		row = next(r for r in res_farmer["data"] if r["application_id"] == self.app_id)
		self.assertEqual(row["farmer_id"], "FRM-TEST-001")
		self.assertEqual(row["fayda_id"], "FAYDA-TEST-999")

		res_fayda = get_all_loans(fayda_id="FAYDA-TEST")
		self.assertEqual(res_fayda["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_fayda["data"]))

		res_search_fayda = get_all_loans(search_query="FAYDA-TEST-999")
		self.assertEqual(res_search_fayda["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_search_fayda["data"]))

		res_search_farmer = get_all_loans(search_query="FRM-TEST-001")
		self.assertEqual(res_search_farmer["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_search_farmer["data"]))

		# get_full_profile keeps farmer_id and fayda_id distinct
		profile = get_full_profile(application_id=self.app_id)["data"]
		self.assertEqual(profile["farmer_id"], "FRM-TEST-001")
		self.assertEqual(profile["fayda_id"], "FAYDA-TEST-999")

		# Non-matching filter excludes the row
		res_miss = get_all_loans(fayda_id="NO-SUCH-FAYDA")
		self.assertEqual(res_miss["status"], "success")
		self.assertFalse(any(r["application_id"] == self.app_id for r in res_miss["data"]))

	def test_2e_get_all_loans_status_filters_the_bank_stage(self):
		"""`status` filters by stage label, stage_id, external_code or 'Draft'."""
		res_active = get_all_loans(status="Draft")
		self.assertEqual(res_active["status"], "success")
		self.assertTrue(any(r["application_id"] == self.app_id for r in res_active["data"]))

		# Unknown status is a 400 validation error
		frappe.local.response = frappe._dict({"http_status_code": 200})
		res_unknown = get_all_loans(status="NO-SUCH-STAGE")
		self.assertEqual(res_unknown["status"], "error")
		self.assertEqual(res_unknown["code"], "VALIDATION_ERROR")
		frappe.local.response["http_status_code"] = 200

	def test_3_get_basic_profile(self):
		res = get_basic_profile(lead_id="TEST_LEAD_999")
		self.assertEqual(res["status"], "success")
		self.assertTrue(res["data"]["farmer_profile_created"])
		self.assertEqual(res["data"]["first_name"], "API_TEST_FARMER")
		self.assertEqual(res["data"]["phone_number"], "+251999888777")
		self.assertEqual(res["data"]["consent_request"]["farmer_fayda_id"], "123456789")
		self.assertNotIn("loan_amount", res["data"])

		# Verify consent fields are NOT returned by default
		self.assertNotIn("websub_delivered_at", res["data"])
		self.assertNotIn("consent_type", res["data"])
		self.assertNotIn("purpose", res["data"])
		self.assertNotIn("validity_from", res["data"])
		self.assertNotIn("validity_to", res["data"])
		self.assertNotIn("requested_data_fields", res["data"])

		# Request with include_consent_data=1
		from oan_auth_service.api.utils import to_tz_aware_iso

		res_consent = get_basic_profile(lead_id="TEST_LEAD_999", include_consent_data=1)
		self.assertEqual(res_consent["status"], "success")
		self.assertEqual(res_consent["data"]["websub_delivered_at"], to_tz_aware_iso("2026-06-11 13:00:00"))
		self.assertEqual(res_consent["data"]["consent_type"], "Personal Data Sharing")
		self.assertEqual(res_consent["data"]["purpose"], "Loan Credit Risk Analysis")
		self.assertEqual(res_consent["data"]["validity_from"], "2026-06-11")
		self.assertEqual(res_consent["data"]["validity_to"], "2027-06-11")
		self.assertIn("requested_data_fields", res_consent["data"])
		self.assertEqual(len(res_consent["data"]["requested_data_fields"]), 2)
		fields_dict = {
			f["field_name"]: f["field_value"] for f in res_consent["data"]["requested_data_fields"]
		}
		self.assertEqual(fields_dict["Phone Number"], "+251999888777")
		self.assertEqual(fields_dict["Location"], "Addis Ababa")

	def test_3_get_basic_profile_errors(self):
		# Missing lead_id
		res = get_basic_profile(lead_id=None)
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR")

		# Reset response status code for next assertions
		frappe.local.response["http_status_code"] = 200

		# Nonexistent lead_id
		res_nonexistent = get_basic_profile(lead_id="LEAD-2026-00000")
		self.assertEqual(frappe.local.response.get("http_status_code"), 404)
		self.assertEqual(res_nonexistent.get("status"), "error")
		self.assertEqual(res_nonexistent.get("code"), "NOT_FOUND")
		self.assertEqual(res_nonexistent.get("message"), "A2C Lead LEAD-2026-00000 not found")
		frappe.local.response["http_status_code"] = 200

	def test_3c_get_basic_profile_pending_consent(self):
		# 1. Create a lead with no farmer profile linked
		lead_name = "TEST_LEAD_PENDING"
		if not frappe.db.exists("A2C Lead", lead_name):
			lead = frappe.get_doc(
				{
					"doctype": "A2C Lead",
					"phone_number": "+251999888111",
					"lead_source": "Agent Entry",
					"status": "Active",
				}
			)
			lead.insert(ignore_permissions=True)
			set_column("A2C Lead", "name", lead_name, name=lead.name)

		# Ensure no farmer profile is linked
		frappe.db.set_value("A2C Lead", lead_name, "farmer_profile", None)
		# Delete any existing consent requests for this test lead
		frappe.db.delete(
			"A2C Consent Request", {"reference_doctype": "A2C Lead", "reference_name": lead_name}
		)

		# 2. Call get_basic_profile - should return 400 ValidationError response
		res_error = get_basic_profile(lead_id=lead_name)
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res_error.get("status"), "error")
		self.assertEqual(res_error.get("code"), "VALIDATION_ERROR")
		self.assertIn("Farmer Profile not found", res_error.get("message"))
		frappe.local.response["http_status_code"] = 200

		# 3. Create a pending consent request linked to this lead
		consent = frappe.get_doc(
			{
				"doctype": "A2C Consent Request",
				"farmer": "Pending Farmer",
				"farmer_fayda_id": "987654321",
				"partner": "Test Partner",
				"reference_doctype": "A2C Lead",
				"reference_name": lead_name,
				"status": "Pending OTP",
			}
		)
		consent.insert(ignore_permissions=True)

		# 4. Call get_basic_profile again - should return 200 with farmer_profile_created: False
		res = get_basic_profile(lead_id=lead_name)
		self.assertEqual(res["status"], "success")
		self.assertFalse(res["data"]["farmer_profile_created"])
		self.assertEqual(res["data"]["consent_request"]["name"], consent.name)
		self.assertEqual(res["data"]["consent_request"]["status"], "Pending OTP")

		# Clean up
		frappe.delete_doc("A2C Consent Request", consent.name, ignore_permissions=True, force=True)
		frappe.delete_doc("A2C Lead", lead_name, ignore_permissions=True, force=True)

	def test_3b_update_basic_profile(self):
		existing_area = frappe.db.get_value("A2C Administrative Area", {"is_active": 1}, "name")
		if not existing_area:
			existing_area = (
				frappe.get_doc(
					{
						"doctype": "A2C Administrative Area",
						"code": f"TEST-BP-{frappe.generate_hash(length=6)}",
						"area_name": "Sidama",
						"level_name": "Region",
						"is_active": 1,
					}
				)
				.insert(ignore_permissions=True)
				.name
			)
		res = update_basic_profile(
			lead_id="TEST_LEAD_999",
			email="updated_farmer@example.com",
			administrative_area=existing_area,
		)
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["email"], "updated_farmer@example.com")
		self.assertEqual(res["data"]["administrative_area"], existing_area)

		# Verify database documents got updated
		lead_doc = frappe.get_doc("A2C Lead", "TEST_LEAD_999")
		farmer_doc = frappe.get_doc("A2C Farmer Profile", lead_doc.farmer_profile)
		self.assertEqual(farmer_doc.email, "updated_farmer@example.com")
		self.assertEqual(farmer_doc.administrative_area, existing_area)
		self.assertEqual(lead_doc.email, "updated_farmer@example.com")

	def test_4_get_full_profile(self):
		res = get_full_profile(application_id=self.app_id)
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["first_name"], "API_TEST_FARMER")
		self.assertEqual(res["data"]["loan_amount"], 5000.0)
		self.assertEqual(res["data"]["status"], "Draft")

	def test_5_supporting_documents(self):
		# Create a File document programmatically
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "test_doc.png",
				"content": b"dummy content",
				"attached_to_doctype": "A2C Loan Application",
				"attached_to_name": self.app_id,
				"is_private": 1,
			}
		)
		file_doc.insert(ignore_permissions=True)
		file_id = file_doc.name

		# 1. Get supporting documents
		res = get_supporting_documents(application_id=self.app_id)
		self.assertEqual(res["status"], "success")
		self.assertEqual(len(res["data"]), 1)
		self.assertEqual(res["data"][0]["name"], file_id)

		# 1.5 Download supporting document
		response = download_supporting_document(file_id=file_id)
		self.assertEqual(response.get_data(), b"dummy content")
		self.assertEqual(
			response.headers["Content-Disposition"],
			"attachment; filename=\"test_doc.png\"; filename*=UTF-8''test_doc.png",
		)
		self.assertEqual(response.content_type, "image/png")

		# Test downloading with view=1 (inline)
		response = download_supporting_document(file_id=file_id, view=1)
		self.assertTrue(response.headers["Content-Disposition"].startswith("inline;"))

		# 2. Delete supporting document
		res_del = delete_supporting_document(application_id=self.app_id, file_id=file_id)
		self.assertEqual(res_del["status"], "success")
		self.assertEqual(res_del["message"], "Document deleted successfully.")

		# 3. Check if file is actually deleted
		self.assertFalse(frappe.db.exists("File", file_id))

		# 4. Get again, should be empty
		res_after = get_supporting_documents(application_id=self.app_id)
		self.assertEqual(res_after["status"], "success")
		self.assertEqual(len(res_after["data"]), 0)

		# 5. Check audit event
		audit_events = frappe.get_all(
			"A2C Loan Application Audit Event",
			filters={"loan_application": self.app_id, "event_type": "Document Deleted"},
			fields=["event_type", "event_title", "event_description"],
		)
		self.assertEqual(len(audit_events), 1)
		self.assertEqual(audit_events[0]["event_type"], "Document Deleted")
		self.assertIn("Deleted document: test_doc.png", audit_events[0]["event_description"])

	def test_6_update_loan_step(self):
		# Ensure it starts at 1
		frappe.db.set_value("A2C Loan Application", self.app_id, "current_step", 1)

		# 1. Invalid jump: 1 to 3 should raise ValidationError
		res = update_loan_step(application_id=self.app_id, step=3)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR")

		# 2. Valid sequential step: 1 to 2
		res = update_loan_step(application_id=self.app_id, step=2)
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["message"], "Loan application step updated to 2")

		# 3. Invalid jump: 2 to 4 should raise ValidationError
		res = update_loan_step(application_id=self.app_id, step=4)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR")

		# 4. Valid sequential step: 2 to 3
		res = update_loan_step(application_id=self.app_id, step=3)
		self.assertEqual(res["status"], "success")

		# 5. Backward step: 3 to 1 should be allowed
		res = update_loan_step(application_id=self.app_id, step=1)
		self.assertEqual(res["status"], "success")

		# 6. Step out of bounds: 0 or 5 should raise ValidationError
		res = update_loan_step(application_id=self.app_id, step=0)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR")

		res = update_loan_step(application_id=self.app_id, step=5)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR")

	def test_7_rejected_loan_status_locked(self):
		# Reject follows the legal workflow path Draft -> Processing -> Rejected. Rejection is a
		# submit action, so the record ends at docstatus 1 (frozen).

		# Clean up any pre-existing audit events for this application
		frappe.db.delete("A2C Loan Application Audit Event", {"loan_application": self.app_id})

		res = update_loan_status(application_id=self.app_id, status="Submitted")
		self.assertEqual(res["status"], "success")
		res = update_loan_status(
			application_id=self.app_id,
			status="Rejected",
			reason="Insufficient collateral provided.",
		)
		self.assertEqual(res["status"], "success")

		doc = frappe.get_doc("A2C Loan Application", self.app_id)
		self.assertEqual(doc.status, "Rejected")
		self.assertEqual(doc.stage_label, "Rejected")
		self.assertEqual(doc.docstatus, 1)

		# Verify audit events were created for both transitions
		audit_events = frappe.get_all(
			"A2C Loan Application Audit Event",
			filters={"loan_application": self.app_id},
			fields=["event_type", "event_title", "event_description"],
			order_by="creation asc",
		)
		self.assertEqual(len(audit_events), 2)

		# First event: Draft -> Submitted
		self.assertEqual(audit_events[0]["event_type"], "Status Changed")
		self.assertEqual(audit_events[0]["event_title"], "Status Updated")
		self.assertIn("Submitted", audit_events[0]["event_description"])
		self.assertIn("Administrator", audit_events[0]["event_description"])

		# Second event: Submitted -> Rejected (with reason)
		self.assertIn("Rejected", audit_events[1]["event_description"])
		self.assertIn("Insufficient collateral provided.", audit_events[1]["event_description"])
		self.assertIn("Administrator", audit_events[1]["event_description"])

		# A further transition is illegal from a terminal state and rejected.
		res = update_loan_status(application_id=self.app_id, status="Draft")
		self.assertEqual(res["status"], "error")

		# No additional audit event should be created for the failed transition
		audit_count = frappe.db.count("A2C Loan Application Audit Event", {"loan_application": self.app_id})
		self.assertEqual(audit_count, 2)

		# The submitted record is frozen: a direct edit + save is blocked by docstatus.
		doc.status = "In Transition"
		self.assertRaises(frappe.ValidationError, doc.save)

	def _lead_state(self):
		return frappe.db.get_value("A2C Lead", "TEST_LEAD_999", ["status", "workflow_state"])

	def _lead_sync_events(self):
		return frappe.get_all(
			"A2C Lead Audit Event",
			filters={"lead": "TEST_LEAD_999", "event_description": ["like", f"%{self.app_id}%"]},
			pluck="event_description",
		)

	def test_7c_completed_loan_grants_lead(self):
		# The lead starts Verified, so the sync moves it to Loan Disbursed on Disbursed.
		update_loan_status(application_id=self.app_id, status="Submitted")
		res = update_loan_status(application_id=self.app_id, status="Disbursed")
		self.assertEqual(res["status"], "success")

		self.assertEqual(self._lead_state(), ("Loan Disbursed", "Loan Disbursed"))
		events = self._lead_sync_events()
		self.assertEqual(len(events), 2)
		self.assertTrue(any("Changed to Loan Disbursed" in e for e in events))

	def test_7d_rejected_loan_rejects_lead(self):
		update_loan_status(application_id=self.app_id, status="Submitted")
		res = update_loan_status(application_id=self.app_id, status="Rejected", reason="Low score.")
		self.assertEqual(res["status"], "success")

		self.assertEqual(self._lead_state(), ("Loan Rejected", "Loan Rejected"))
		self.assertIn("Changed to Loan Rejected", self._lead_sync_events()[0])

	def test_7e_processed_lead_is_granted(self):
		# Loan In Review is a locked status for plain saves; the workflow transition must still land.
		frappe.db.set_value(
			"A2C Lead",
			"TEST_LEAD_999",
			{"status": "Loan In Review", "workflow_state": "Loan In Review"},
		)
		update_loan_status(application_id=self.app_id, status="Submitted")
		update_loan_status(application_id=self.app_id, status="Disbursed")

		self.assertEqual(self._lead_state(), ("Loan Disbursed", "Loan Disbursed"))

	def test_7f_dormant_lead_is_left_alone(self):
		frappe.db.set_value("A2C Lead", "TEST_LEAD_999", {"status": "Dormant", "workflow_state": "Dormant"})
		update_loan_status(application_id=self.app_id, status="Submitted")
		res = update_loan_status(application_id=self.app_id, status="Disbursed")

		self.assertEqual(res["status"], "success")
		self.assertEqual(frappe.db.get_value("A2C Loan Application", self.app_id, "status"), "Disbursed")
		self.assertEqual(self._lead_state(), ("Dormant", "Dormant"))
		self.assertEqual(self._lead_sync_events(), [])

	def test_7b_invalid_status_rejected_by_validator(self):
		res = update_loan_status(application_id=self.app_id, status="NotARealState")
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		frappe.local.response["http_status_code"] = 200

	# --- A2C-605: the stage hierarchy -------------------------------------------------

	def _stage_id(self, label):
		return frappe.db.get_value("A2C Loan Status Stage", {"bank": "Test Bank", "label": label}, "stage_id")

	def _move(self, label):
		return update_loan_status(application_id=self.app_id, status=self._stage_id(label))

	def _stage_and_audit_count(self):
		return (
			frappe.db.get_value("A2C Loan Application", self.app_id, ["status", "stage_label"]),
			frappe.db.count("A2C Loan Application Audit Event", {"loan_application": self.app_id}),
		)

	def _assert_refused(self, res, message):
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertEqual(res["message"], message)
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		frappe.local.response["http_status_code"] = 200

	def _setUp_stage_hierarchy(self):
		from oan_a2c.a2c_marketplace.stages import invalidate_stage_map_cache

		# setUpClass renames the seeded stages' bank with a raw UPDATE, which never
		# reaches the cache's invalidation hook.
		invalidate_stage_map_cache("Test Bank")
		frappe.db.delete("A2C Loan Application Audit Event", {"loan_application": self.app_id})

	def test_7g_forward_move_and_skip_succeed(self):
		self._setUp_stage_hierarchy()
		for label in ("Submitted", "Approved"):  # Submitted -> Approved skips In Review
			res = self._move(label)
			self.assertEqual(res["status"], "success", res)
			self.assertEqual(frappe.db.get_value("A2C Loan Application", self.app_id, "stage_label"), label)

		res = self._move("Disbursed")
		self.assertEqual(res["status"], "success", res)
		self.assertEqual(self._stage_and_audit_count(), (("Disbursed", "Disbursed"), 3))

	def test_7h_backward_and_same_stage_moves_refused(self):
		self._setUp_stage_hierarchy()
		self._move("Submitted")
		self._move("Approved")
		self.assertEqual(self._stage_and_audit_count(), (("Approved", "Approved"), 2))

		# Backward move among non-terminal pipeline states succeeds.
		res = self._move("In Review")
		self.assertEqual(res["status"], "success", res)
		self.assertEqual(self._stage_and_audit_count(), (("In Review", "In Review"), 3))

		# Moving back again via a bare archetype name also succeeds.
		res = update_loan_status(application_id=self.app_id, status="Submitted")
		self.assertEqual(res["status"], "success", res)
		self.assertEqual(self._stage_and_audit_count(), (("Submitted", "Submitted"), 4))

		before = self._stage_and_audit_count()
		# Moving to the current stage and moving to Draft remain refused.
		self._assert_refused(self._move("Submitted"), "The application is already at 'Submitted'.")
		self._assert_refused(
			update_loan_status(application_id=self.app_id, status="Draft"),
			"Cannot change status from 'Submitted' to 'Draft'.",
		)

		self.assertEqual(self._stage_and_audit_count(), before)

	def test_7i_reject_from_a_middle_stage_succeeds(self):
		self._setUp_stage_hierarchy()
		self._move("Submitted")

		res = self._move("Rejected")
		self.assertEqual(res["status"], "success", res)
		self.assertEqual(self._stage_and_audit_count(), (("Rejected", "Rejected"), 2))

	def _with_second_completed_stage(self):
		"""A second Disbursed stage, so a final application can be pointed at another
		stage of its own archetype -- the one change the workflow itself would allow."""
		frappe.get_doc(
			{
				"doctype": "A2C Loan Status Stage",
				"bank": "Test Bank",
				"label": "Closed",
				"archetype_state": "Disbursed",
				"sequence": 7,
			}
		).insert(ignore_permissions=True)

		def remove():
			frappe.db.delete("A2C Loan Status Stage", {"bank": "Test Bank", "label": "Closed"})
			from oan_a2c.a2c_marketplace.stages import invalidate_stage_map_cache

			invalidate_stage_map_cache("Test Bank")

		self.addCleanup(remove)

	def _assert_refused_after_submission(self, res):
		# Frappe's own guard on a submitted document's fields; the stage fields are not
		# allow_on_submit.
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertIn("Not allowed to change", res["message"])
		self.assertIn("after submission", res["message"])
		frappe.local.response["http_status_code"] = 200

	def test_7j_final_applications_cannot_change(self):
		self._setUp_stage_hierarchy()
		self._with_second_completed_stage()
		self._move("Submitted")
		self._move("Disbursed")
		before = self._stage_and_audit_count()
		self.assertEqual(before, (("Disbursed", "Disbursed"), 2))

		self._assert_refused(self._move("Disbursed"), "The application is already at 'Disbursed'.")
		self._assert_refused(self._move("Approved"), "Cannot change status from 'Disbursed' to 'Approved'.")
		self._assert_refused(self._move("Rejected"), "Cannot change status from 'Disbursed' to 'Rejected'.")
		self._assert_refused(
			update_loan_status(application_id=self.app_id, status="Rejected"),
			"Cannot change status from 'Disbursed' to 'Rejected'.",
		)
		self._assert_refused_after_submission(self._move("Closed"))
		self.assertEqual(self._stage_and_audit_count(), before)

	def test_7k_rejected_application_cannot_change(self):
		self._setUp_stage_hierarchy()
		self._move("Submitted")
		self._move("Rejected")
		before = self._stage_and_audit_count()

		self._assert_refused(self._move("Rejected"), "The application is already at 'Rejected'.")
		self._assert_refused(self._move("Disbursed"), "Cannot change status from 'Rejected' to 'Disbursed'.")
		self._assert_refused(self._move("Approved"), "Cannot change status from 'Rejected' to 'Approved'.")
		self._assert_refused(
			update_loan_status(application_id=self.app_id, status="Rejected"),
			"The application is already at 'Rejected'.",
		)
		self.assertEqual(self._stage_and_audit_count(), before)

	def test_7l_workflow_refusal_writes_nothing(self):
		# Draft -> Disbursed has no workflow transition; it is refused before the stage save.
		self._setUp_stage_hierarchy()
		self._assert_refused(self._move("Disbursed"), "Cannot change status from 'Draft' to 'Disbursed'.")

		row = frappe.db.get_value(
			"A2C Loan Application", self.app_id, ["status", "stage_id", "stage_label"], as_dict=True
		)
		self.assertEqual((row.status, row.stage_id, row.stage_label), ("Draft", None, None))
		self.assertEqual(
			frappe.db.count("A2C Loan Application Audit Event", {"loan_application": self.app_id}), 0
		)

	def test_7m_failure_inside_the_workflow_takes_the_stage_back(self):
		# The stage is saved before apply_workflow runs. handle_api_errors does not roll back
		# and a PATCH commits when it returns, so without the savepoint the new stage would
		# outlive the 400.
		self._setUp_stage_hierarchy()
		with patch("frappe.model.workflow.apply_workflow", side_effect=frappe.ValidationError("boom")):
			self._assert_refused(self._move("Submitted"), "boom")

		row = frappe.db.get_value(
			"A2C Loan Application", self.app_id, ["status", "stage_id", "stage_label"], as_dict=True
		)
		self.assertEqual((row.status, row.stage_id, row.stage_label), ("Draft", None, None))
		self.assertEqual(
			frappe.db.count("A2C Loan Application Audit Event", {"loan_application": self.app_id}), 0
		)

	def test_7n_stage_order_holds_for_a_plain_save(self):
		# Backward stage moves are now allowed on a plain save as well.
		self._setUp_stage_hierarchy()
		self._move("Submitted")
		self._move("Approved")

		doc = frappe.get_doc("A2C Loan Application", self.app_id)
		doc.stage_id, doc.stage_label = self._stage_id("Verified"), "Verified"
		doc.save()
		self.assertEqual(frappe.db.get_value("A2C Loan Application", self.app_id, "stage_label"), "Verified")

		doc.reload()
		doc.stage_id, doc.stage_label = self._stage_id("Rejected"), "Rejected"
		doc.save()
		self.assertEqual(frappe.db.get_value("A2C Loan Application", self.app_id, "stage_label"), "Rejected")

	def test_8_create_loan_application_copies_profile_details(self):
		# 1. Clean up any existing loan application for TEST_LEAD_999 first (since setUp creates one)
		app_name = frappe.db.exists("A2C Loan Application", {"lead_id": "TEST_LEAD_999"})
		if app_name:
			force_delete_loan(app_name)

		# Clean up existing credit info
		frappe.db.delete("A2C Credit Information", {"lead": "TEST_LEAD_999"})

		# 2. Setup Farmer Profile details
		farmer_profile_name = frappe.db.get_value("A2C Lead", "TEST_LEAD_999", "farmer_profile")
		farmer = frappe.get_doc("A2C Farmer Profile", farmer_profile_name)
		farmer.gender = "Male"
		farmer.marital_status = "Married"
		farmer.education_level = "Degree and above"
		farmer.save(ignore_permissions=True)

		# 3. Ensure a test bank + loan product exist so create_loan_application can resolve the bank
		_test_bank, test_product = self._loan_api_bank_and_product()

		# 3. Create Credit Info with loan_product so bank can be resolved. Credit info can only
		# be added before verification (A2C-561), so add it while the lead is Active and then
		# put the lead back to Verified, as in the real flow.
		frappe.db.set_value("A2C Lead", "TEST_LEAD_999", {"status": "Active", "workflow_state": "Active"})
		credit_info = frappe.get_doc(
			{
				"doctype": "A2C Credit Information",
				"lead": "TEST_LEAD_999",
				"loan_type": "Input loan (seeds, agrochemicals)",
				"loan_amount": 12000,
				"purpose_message": "Test loan purpose",
				"loan_product": test_product,
			}
		)
		credit_info.insert(ignore_permissions=True)
		frappe.db.set_value("A2C Lead", "TEST_LEAD_999", {"status": "Verified", "workflow_state": "Verified"})

		# 4. Call create_loan_application API
		res = create_loan_application(lead_id="TEST_LEAD_999")
		self.assertEqual(res["status"], "success")
		app_id = res["data"]["application_id"]

		# Loan creation does NOT change the lead status (that is driven via the Lead Workflow
		# by the frontend through update_lead_status). The new loan starts in Draft.
		loan_status = frappe.db.get_value("A2C Loan Application", app_id, "status")
		self.assertEqual(loan_status, "Draft")

		# 5. Fetch the newly created loan application and assert fields were copied
		loan_app = frappe.get_doc("A2C Loan Application", app_id)
		self.assertEqual(loan_app.gender, "Male")
		self.assertEqual(loan_app.marital_status, "Married")
		self.assertEqual(loan_app.education_level, "Degree and above")
		self.assertEqual(float(loan_app.loan_amount), 12000.0)
		self.assertEqual(loan_app.loan_reason, "Test loan purpose")

		# 6. Call get_full_profile API and verify response omits removed farmer/farm profile fields
		profile_res = get_full_profile(application_id=app_id)
		self.assertEqual(profile_res["status"], "success")
		for removed_field in (
			"gender",
			"marital_status",
			"education_level",
		):
			self.assertNotIn(removed_field, profile_res["data"])

		# Clean up
		frappe.delete_doc("A2C Loan Application", app_id, ignore_permissions=True, force=True)
		frappe.delete_doc("A2C Credit Information", credit_info.name, ignore_permissions=True, force=True)

	def test_8b_create_loan_application_refuses_a_suspended_banks_product(self):
		"""Credit info saved while the bank was Active cannot become an application once
		the bank is Suspended (A2C-575)."""
		app_name = frappe.db.exists("A2C Loan Application", {"lead_id": "TEST_LEAD_999"})
		if app_name:
			force_delete_loan(app_name)
		frappe.db.delete("A2C Credit Information", {"lead": "TEST_LEAD_999"})

		test_bank, test_product = self._loan_api_bank_and_product()
		# Credit info can only be added before verification (A2C-561), as in test_8.
		frappe.db.set_value("A2C Lead", "TEST_LEAD_999", {"status": "Active", "workflow_state": "Active"})
		frappe.get_doc(
			{
				"doctype": "A2C Credit Information",
				"lead": "TEST_LEAD_999",
				"loan_type": "Input loan (seeds, agrochemicals)",
				"loan_amount": 12000,
				"purpose_message": "Saved before the bank was suspended",
				"loan_product": test_product,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("A2C Lead", "TEST_LEAD_999", {"status": "Verified", "workflow_state": "Verified"})
		frappe.db.set_value("A2C Participating Bank", test_bank, "status", "Suspended")

		res = create_loan_application(lead_id="TEST_LEAD_999")

		self.assertEqual(res["status"], "error")
		self.assertIn("bank is not active", res["message"])
		self.assertFalse(frappe.db.exists("A2C Loan Application", {"lead_id": "TEST_LEAD_999"}))

	def _loan_api_bank_and_product(self):
		"""An Active bank with an Active product, reused across runs.

		The status is forced every time: a row left over from an older run may still be
		In Review, and test_8b suspends it.
		"""
		test_bank = frappe.db.get_value("A2C Participating Bank", {"bank_code": "TEST_LOAN_API_BANK"}, "name")
		if not test_bank:
			test_bank = (
				frappe.get_doc(
					{
						"doctype": "A2C Participating Bank",
						"registered_city": "Test City",
						"kyc_document": "/private/files/test_kyc.pdf",
						"gro_name": "Test GRO",
						"ops_name": "Test Ops",
						"bank_name": "Test Loan API Bank",
						"bank_code": "TEST_LOAN_API_BANK",
						"status": "Active",
						"entity_type": "Commercial Bank",
						"registered_email": "loanapi@test.com",
						"registered_phone": "+251911000000",
						"registered_region": "Addis Ababa",
						"registered_country": "Ethiopia",
					}
				)
				.insert(ignore_permissions=True)
				.name
			)
		frappe.db.set_value("A2C Participating Bank", test_bank, "status", "Active")

		test_product = frappe.db.get_value(
			"A2C Loan Product", {"bank": test_bank, "status": "Active"}, "name"
		)
		if not test_product:
			test_product = (
				frappe.get_doc(
					{
						"doctype": "A2C Loan Product",
						"product_name": "Test Loan API Product",
						"bank": test_bank,
						"min_interest_rate": 5,
						"max_amount": 100000,
						"tenure_months": 12,
						"status": "Active",
					}
				)
				.insert(ignore_permissions=True)
				.name
			)
		return test_bank, test_product


class TestLoanStatusReadPath(ApiTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.h = frappe.generate_hash(length=6)
		# The hash is hex; a phone needs digits (A2C Participating Bank checks it, A2C-596).
		digits = f"{int(cls.h, 16) % 1_000_000:06d}"

		# Create 2 test banks
		cls.bank_1 = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"bank_name": f"ReadPath Bank 1 {cls.h}",
				"bank_code": f"RP_BANK_1_{cls.h}",
				"registered_phone": f"+251911{digits}",
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO 1",
				"ops_name": "Test Ops 1",
				"status": "Active",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("A2C Participating Bank", cls.bank_1.name, "status", "Active")

		cls.bank_2 = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"bank_name": f"ReadPath Bank 2 {cls.h}",
				"bank_code": f"RP_BANK_2_{cls.h}",
				"registered_phone": f"+251912{digits}",
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO 2",
				"ops_name": "Test Ops 2",
				"status": "Active",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("A2C Participating Bank", cls.bank_2.name, "status", "Active")

		# Load auto-seeded stages for both banks
		cls.stages_bank_1 = {
			s.label: s
			for s in frappe.get_all(
				"A2C Loan Status Stage",
				filters={"bank": cls.bank_1.name},
				fields=["name", "stage_id", "label", "sequence", "archetype_state"],
			)
		}
		cls.stages_bank_2 = {
			s.label: s
			for s in frappe.get_all(
				"A2C Loan Status Stage",
				filters={"bank": cls.bank_2.name},
				fields=["name", "stage_id", "label", "sequence", "archetype_state"],
			)
		}
		for bank_name, stage_map in (
			(cls.bank_1.name, cls.stages_bank_1),
			(cls.bank_2.name, cls.stages_bank_2),
		):
			if "Verified" not in stage_map:
				doc = frappe.get_doc(
					{
						"doctype": "A2C Loan Status Stage",
						"bank": bank_name,
						"label": "Verified",
						"archetype_state": "In Review",
						"sequence": max(s.sequence for s in stage_map.values()) + 1,
					}
				).insert(ignore_permissions=True)
				stage_map["Verified"] = doc

		# Create products
		cls.prod_1 = frappe.get_doc(
			{
				"doctype": "A2C Loan Product",
				"product_name": f"RP Prod 1 {cls.h}",
				"bank": cls.bank_1.name,
				"min_interest_rate": 5,
				"max_amount": 50000,
				"tenure_months": 12,
				"status": "Active",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("A2C Loan Product", cls.prod_1.name, "status", "Active")

		cls.prod_2 = frappe.get_doc(
			{
				"doctype": "A2C Loan Product",
				"product_name": f"RP Prod 2 {cls.h}",
				"bank": cls.bank_2.name,
				"min_interest_rate": 5,
				"max_amount": 50000,
				"tenure_months": 12,
				"status": "Active",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("A2C Loan Product", cls.prod_2.name, "status", "Active")

		# Create users
		cls.farmer_user = f"farmer_rp_{cls.h}@test.com"
		if not frappe.db.exists("User", cls.farmer_user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": cls.farmer_user,
					"first_name": "RPFarmer",
					"roles": [{"role": "A2C Farmer"}],
				}
			).insert(ignore_permissions=True, ignore_mandatory=True)

		cls.dev_agent_user = f"dev_rp_{cls.h}@test.com"
		if not frappe.db.exists("User", cls.dev_agent_user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": cls.dev_agent_user,
					"first_name": "RPDevAgent",
					"roles": [{"role": "A2C Development Agent"}],
				}
			).insert(ignore_permissions=True, ignore_mandatory=True)

		cls.bank_admin_user = f"bank_admin_rp_{cls.h}@test.com"
		if not frappe.db.exists("User", cls.bank_admin_user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": cls.bank_admin_user,
					"first_name": "RPBankAdmin",
					"roles": [{"role": "A2C Bank Admin"}],
				}
			).insert(ignore_permissions=True, ignore_mandatory=True)
			frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": cls.bank_admin_user,
					"allow": "A2C Participating Bank",
					"for_value": cls.bank_1.name,
				}
			).insert(ignore_permissions=True)

		# Create Farmer Profile & Consent
		cls.consent = frappe.get_doc(
			{
				"doctype": "A2C Consent Request",
				"farmer": f"openg2p-rp-{cls.h}",
				"farmer_fayda_id": f"fayda-rp-{cls.h}",
				"status": "Approved",
				"data_fetched_at": frappe.utils.now_datetime(),
				"owner": cls.farmer_user,
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)

		cls.profile = frappe.get_doc(
			{
				"doctype": "A2C Farmer Profile",
				"user": cls.farmer_user,
				"consent_id": cls.consent.name,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
				"region": "Addis Ababa",
				"woreda": "Gulele",
				"kebele": "01",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)

	@classmethod
	def tearDownClass(cls):
		super().tearDownClass()
		frappe.set_user("Administrator")
		frappe.db.delete("A2C Loan Application", {"bank": ["in", [cls.bank_1.name, cls.bank_2.name]]})
		frappe.db.delete("A2C Loan Status Stage", {"bank": ["in", [cls.bank_1.name, cls.bank_2.name]]})
		frappe.db.delete("A2C Loan Product", {"bank": ["in", [cls.bank_1.name, cls.bank_2.name]]})
		frappe.delete_doc("A2C Participating Bank", cls.bank_1.name, force=True)
		frappe.delete_doc("A2C Participating Bank", cls.bank_2.name, force=True)
		frappe.delete_doc("A2C Farmer Profile", cls.profile.name, force=True)
		frappe.delete_doc("A2C Consent Request", cls.consent.name, force=True)

	def test_farmer_list_and_detail_status_progression(self):
		"""1. Farmer list + detail return Submitted (not In Transition) for a submitted application, and Active before submission."""
		from oan_a2c.api.v1.farmer.applications import get_application, list_applications, submit_application

		# Create Draft application
		app = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Self Service",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "Draft",
				"current_step": 1,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
				"owner": self.farmer_user,
			}
		).insert(ignore_permissions=True)

		frappe.set_user(self.farmer_user)

		# Check Draft state in list and detail
		detail_res = get_application(application_id=app.name)
		self.assertEqual(detail_res["data"]["status"], "Draft")
		self.assertIsNone(detail_res["data"]["submitted_at"])
		self.assertIsNone(detail_res["data"]["stage_id"])
		self.assertIsNone(detail_res["data"]["sequence"])
		self.assertFalse(detail_res["data"]["is_terminal"])
		self.assertFalse(detail_res["data"]["is_successful"])

		list_res = list_applications()
		app_row = next(r for r in list_res["data"] if r["application_id"] == app.name)
		self.assertEqual(app_row["status"], "Draft")

		# Submit application. `idempotent` reads frappe.request, which is unbound outside a
		# web request unless an earlier test left a stub behind; pin a non-mutating stub so
		# this test does not depend on test order.
		with patch.object(frappe.local, "request", frappe._dict(method="GET"), create=True):
			submit_res = submit_application(application_id=app.name)
		self.assertEqual(submit_res["status"], "success")
		self.assertIsNotNone(submit_res["data"]["submitted_at"])

		# Check Submitted state in list and detail
		detail_submitted = get_application(application_id=app.name)
		self.assertEqual(detail_submitted["data"]["status"], "Submitted")
		self.assertEqual(detail_submitted["data"]["stage_id"], self.stages_bank_1["Submitted"].stage_id)
		self.assertEqual(detail_submitted["data"]["sequence"], 1)
		self.assertFalse(detail_submitted["data"]["is_terminal"])
		self.assertFalse(detail_submitted["data"]["is_successful"])
		self.assertEqual(detail_submitted["data"]["submitted_at"], submit_res["data"]["submitted_at"])

		list_submitted = list_applications()
		app_row_sub = next(r for r in list_submitted["data"] if r["application_id"] == app.name)
		self.assertEqual(app_row_sub["status"], "Submitted")
		self.assertEqual(app_row_sub["stage_id"], self.stages_bank_1["Submitted"].stage_id)
		self.assertEqual(app_row_sub["sequence"], 1)
		self.assertEqual(app_row_sub["submitted_at"], submit_res["data"]["submitted_at"])

		# Clean up
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app.name, force=True)

	def test_get_all_loans_status_filter_resolves_stage_labels(self):
		"""2. get_all_loans(status="Verified") returns rows instead of 400."""
		from oan_a2c.api.v1.loan_applications import get_all_loans

		app = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Agent",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Verified"].stage_id,
				"stage_label": "Verified",
				"current_step": 2,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
			}
		).insert(ignore_permissions=True)

		frappe.set_user(self.dev_agent_user)
		res = get_all_loans(status="Verified")
		self.assertEqual(res["status"], "success")
		self.assertTrue(any(r["application_id"] == app.name for r in res["data"]))

		# Clean up
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app.name, force=True)

	def test_farmer_list_applications_status_filter_resolves_stage_labels(self):
		"""3. Farmer list_applications(status="Verified") returns rows instead of silently empty."""
		from oan_a2c.api.v1.farmer.applications import list_applications

		app = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Self Service",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Verified"].stage_id,
				"stage_label": "Verified",
				"current_step": 2,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
				"owner": self.farmer_user,
			}
		).insert(ignore_permissions=True)

		frappe.set_user(self.farmer_user)
		res = list_applications(status="Verified")
		self.assertEqual(res["status"], "success")
		self.assertTrue(any(r["application_id"] == app.name for r in res["data"]))

		# Clean up
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app.name, force=True)

	def test_dev_agent_filters_across_banks(self):
		"""4. A Development Agent filtering status="Verified" across two banks whose Verified stages have different stage_ids gets both banks' rows."""
		from oan_a2c.api.v1.loan_applications import get_all_loans

		app_1 = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Agent",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Verified"].stage_id,
				"stage_label": "Verified",
				"current_step": 2,
				"first_name": "RPFarmer",
				"last_name": "Bank1",
				"phone_number": "+251911888111",
			}
		).insert(ignore_permissions=True)

		app_2 = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Agent",
				"farmer_profile": self.profile.name,
				"bank": self.bank_2.name,
				"loan_product": self.prod_2.name,
				"requested_amount": 2000,
				"loan_amount": 2000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_2["Verified"].stage_id,
				"stage_label": "Verified",
				"current_step": 2,
				"first_name": "RPFarmer",
				"last_name": "Bank2",
				"phone_number": "+251911888222",
			}
		).insert(ignore_permissions=True)

		frappe.set_user(self.dev_agent_user)
		res = get_all_loans(status="Verified")
		self.assertEqual(res["status"], "success")

		matched_ids = [r["application_id"] for r in res["data"]]
		self.assertIn(app_1.name, matched_ids)
		self.assertIn(app_2.name, matched_ids)

		# Clean up
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app_1.name, force=True)
		frappe.delete_doc("A2C Loan Application", app_2.name, force=True)

	def test_sync_stages_rename_propagates_to_read_path(self):
		"""5. Renaming a stage through sync_stages changes what the farmer sees on an existing application."""
		from oan_a2c.api.v1.farmer.applications import get_application
		from oan_a2c.api.v1.loan_applications import get_loan_metadata, get_loan_summary
		from oan_a2c.api.v1.seller.loan_stages import sync_stages

		app = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Self Service",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Verified"].stage_id,
				"stage_label": "Verified",
				"current_step": 2,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
				"owner": self.farmer_user,
			}
		).insert(ignore_permissions=True)

		# Rename Verified -> Field Check using sync_stages
		new_stages_payload = [
			{
				"stage_id": self.stages_bank_1["Submitted"].stage_id,
				"label": "Submitted",
				"archetype_state": "Submitted",
				"sequence": 1,
			},
			{
				"stage_id": self.stages_bank_1["In Review"].stage_id,
				"label": "In Review",
				"archetype_state": "In Review",
				"sequence": 2,
			},
			{
				"stage_id": self.stages_bank_1["Verified"].stage_id,
				"label": "Field Check",
				"archetype_state": "In Review",
				"sequence": 3,
			},
			{
				"stage_id": self.stages_bank_1["Approved"].stage_id,
				"label": "Approved",
				"archetype_state": "Approved",
				"sequence": 4,
			},
			{
				"stage_id": self.stages_bank_1["Disbursed"].stage_id,
				"label": "Disbursed",
				"archetype_state": "Disbursed",
				"sequence": 5,
			},
			{
				"stage_id": self.stages_bank_1["Rejected"].stage_id,
				"label": "Rejected",
				"archetype_state": "Rejected",
				"sequence": 6,
			},
		]
		frappe.set_user(self.bank_admin_user)
		sync_stages(stages=new_stages_payload)

		# Read application as farmer
		frappe.set_user(self.farmer_user)
		detail = get_application(application_id=app.name)
		self.assertEqual(detail["data"]["status"], "Field Check")

		# Check metadata
		meta_res = get_loan_metadata()
		status_names = [s["status"] for s in meta_res["data"]["statuses"]]
		self.assertIn("Field Check", status_names)

		# Restore original stage name for clean state
		new_stages_payload[2]["label"] = "Verified"
		frappe.set_user(self.bank_admin_user)
		sync_stages(stages=new_stages_payload)
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app.name, force=True)

	def test_no_consumer_response_contains_in_transition(self):
		"""6. No consumer response contains the string 'In Transition' — assert over full JSON of each read endpoint."""
		import json

		from oan_a2c.api.v1.farmer.applications import get_application, list_applications
		from oan_a2c.api.v1.farmer.dashboard import get_dashboard_summary
		from oan_a2c.api.v1.loan_applications import (
			get_all_loans,
			get_full_profile,
			get_loan_metadata,
			get_loan_summary,
		)

		app_agent = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Agent",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Submitted"].stage_id,
				"stage_label": "Submitted",
				"current_step": 1,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
			}
		).insert(ignore_permissions=True)

		app_farmer = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Self Service",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Submitted"].stage_id,
				"stage_label": "Submitted",
				"current_step": 1,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
				"owner": self.farmer_user,
			}
		).insert(ignore_permissions=True)

		# 1. get_all_loans
		frappe.set_user(self.dev_agent_user)
		res_all = get_all_loans()
		self.assertEqual(res_all["status"], "success")
		self.assertNotIn("In Transition", json.dumps(res_all))

		# 2. get_full_profile
		res_profile = get_full_profile(application_id=app_agent.name)
		self.assertEqual(res_profile["status"], "success")
		self.assertNotIn("In Transition", json.dumps(res_profile))

		# 3. get_loan_metadata
		res_meta = get_loan_metadata()
		self.assertEqual(res_meta["status"], "success")
		self.assertNotIn("In Transition", json.dumps(res_meta))

		# 4. get_loan_summary
		res_summary = get_loan_summary()
		self.assertEqual(res_summary["status"], "success")
		self.assertNotIn("In Transition", json.dumps(res_summary))

		# 5. Farmer list_applications
		frappe.set_user(self.farmer_user)
		res_farmer_list = list_applications()
		self.assertEqual(res_farmer_list["status"], "success")
		self.assertNotIn("In Transition", json.dumps(res_farmer_list))

		# 6. Farmer get_application
		res_farmer_app = get_application(application_id=app_farmer.name)
		self.assertEqual(res_farmer_app["status"], "success")
		self.assertNotIn("In Transition", json.dumps(res_farmer_app))

		# 7. Farmer get_dashboard_summary
		res_dash = get_dashboard_summary()
		self.assertEqual(res_dash["status"], "success")
		self.assertNotIn("In Transition", json.dumps(res_dash))

		# Clean up
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app_agent.name, force=True)
		frappe.delete_doc("A2C Loan Application", app_farmer.name, force=True)

	def test_get_loan_metadata_caller_scoping(self):
		"""Bank users do not receive 'Active' in loan metadata; farmers and bank-unbound users do."""
		from oan_a2c.api.v1.loan_applications import get_loan_metadata

		# Bank Admin caller
		frappe.set_user(self.bank_admin_user)
		bank_meta = get_loan_metadata()
		bank_statuses = [s["status"] for s in bank_meta["data"]["statuses"]]
		self.assertNotIn("Draft", bank_statuses)
		self.assertIn("Submitted", bank_statuses)

		# Farmer caller
		frappe.set_user(self.farmer_user)
		farmer_meta = get_loan_metadata()
		farmer_statuses = [s["status"] for s in farmer_meta["data"]["statuses"]]
		self.assertIn("Draft", farmer_statuses)

		# Dev Agent caller (bank-unbound)
		frappe.set_user(self.dev_agent_user)
		dev_meta = get_loan_metadata()
		dev_statuses = [s["status"] for s in dev_meta["data"]["statuses"]]
		self.assertIn("Draft", dev_statuses)

	def test_get_full_profile_hides_current_step_for_bank_caller(self):
		"""Bank callers do not see current_step in get_full_profile; unbound and farmer callers do."""
		from oan_a2c.api.v1.loan_applications import get_all_loans, get_full_profile

		frappe.set_user("Administrator")
		# Farmer-sourced application for testing bank and farmer callers
		app_farmer = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Self Service",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Submitted"].stage_id,
				"stage_label": "Submitted",
				"current_step": 2,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
				"owner": self.farmer_user,
			}
		).insert(ignore_permissions=True)

		# Agent-sourced application for testing Development Agent (unbound) caller
		app_agent = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Agent",
				"farmer_profile": self.profile.name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"consent_id": self.consent.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Submitted"].stage_id,
				"stage_label": "Submitted",
				"current_step": 2,
				"first_name": "RPFarmer",
				"last_name": "Test",
				"phone_number": "+251911888111",
				"owner": self.dev_agent_user,
			}
		).insert(ignore_permissions=True)

		# Bank Admin caller (step omitted from get_full_profile and get_all_loans)
		frappe.set_user(self.bank_admin_user)
		bank_res = get_full_profile(application_id=app_farmer.name)
		self.assertEqual(bank_res["status"], "success")
		self.assertNotIn("current_step", bank_res["data"])

		bank_list = get_all_loans()
		self.assertEqual(bank_list["status"], "success")
		matching = [r for r in bank_list["data"] if r.get("application_id") == app_farmer.name]
		if matching:
			self.assertNotIn("step", matching[0])

		# Dev Agent caller (unbound - sees agent-sourced application with step visible)
		frappe.set_user(self.dev_agent_user)
		dev_res = get_full_profile(application_id=app_agent.name)
		self.assertEqual(dev_res["status"], "success")
		self.assertIn("current_step", dev_res["data"])
		self.assertEqual(dev_res["data"]["current_step"], 2)

		dev_list = get_all_loans()
		self.assertEqual(dev_list["status"], "success")
		matching_dev = [r for r in dev_list["data"] if r.get("application_id") == app_agent.name]
		if matching_dev:
			self.assertIn("step", matching_dev[0])
			self.assertEqual(matching_dev[0]["step"], 2)

		# Farmer caller (sees self-service application with step visible)
		frappe.set_user(self.farmer_user)
		farmer_res = get_full_profile(application_id=app_farmer.name)
		self.assertEqual(farmer_res["status"], "success")
		self.assertIn("current_step", farmer_res["data"])
		self.assertEqual(farmer_res["data"]["current_step"], 2)

		# Cleanup
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app_farmer.name, force=True)
		frappe.delete_doc("A2C Loan Application", app_agent.name, force=True)

	def test_dynamic_farmer_json_webhook_and_profile_integration(self):
		"""Dynamic farmer data is saved as JSON and preserved across profiles and loan applications."""
		import json

		from oan_a2c.api.v1.loan_applications import get_basic_profile, get_full_profile
		from oan_a2c.api.v1.webhook_consent_data import process_consent_data

		frappe.set_user("Administrator")
		# The webhook upserts a profile keyed on the *farmer account*, so this
		# resolves to cls.profile rather than creating a fresh one. Nine other tests
		# in this class link against cls.profile.name, so the fixture is snapshotted
		# here and restored in cleanup instead of being deleted.
		profile_snapshot = frappe.db.get_value(
			"A2C Farmer Profile",
			self.profile.name,
			["consent_id", "first_name", "last_name", "phone_number", "region", "woreda", "kebele"],
			as_dict=True,
		)

		consent_uuid = f"test-consent-{self.h}"
		frappe.set_user(self.farmer_user)
		consent_req = frappe.get_doc(
			{
				"doctype": "A2C Consent Request",
				"openg2p_consent_id": consent_uuid,
				"farmer": "Dynamic Farmer",
				"farmer_fayda_id": f"FAYDA-{self.h}",
				"partner": "Test Partner",
				"status": "Pending OTP",
			}
		).insert(ignore_permissions=True)

		# Dynamic webhook payload with arbitrary dynamic fields
		webhook_payload = {
			"source": "g2p_ati_consent_mgt",
			"event_type": "WEBSUB_INDIVIDUAL_UPDATED",
			"published_at": "2026-09-01 10:00:00",
			"consent": {
				"id": 9999,
				"consent_creation_request_id": consent_uuid,
				"status": "approved",
			},
			"farmer": {"id": 12345, "name": "Dynamic TestFarmer"},
			# selected_data is the composite's farmer-profile message; anything else it carries
			# is kept verbatim in the consent request's raw_consent_data.
			"selected_data": composite_message(
				f"FAYDA-{self.h}",
				"Dynamic",
				"TestFarmer",
				"+251911999888",
				**{
					"Custom Dynamic Field": "Custom Dynamic Value",
					"Soil Mineral Analysis": {"nitrogen": 45, "ph": 6.5},
					"Irrigation Methods": ["Drip", "Rainfed"],
				},
			),
		}

		# Process the webhook
		process_consent_data(webhook_payload, consent_req.name, consent_uuid)

		# Verify Consent Request stored raw_consent_data
		updated_consent = frappe.get_doc("A2C Consent Request", consent_req.name)
		self.assertEqual(updated_consent.status, "Approved")
		self.assertIsNotNone(updated_consent.raw_consent_data)

		# Verify Farmer Profile stored the core columns
		profile_name = frappe.db.get_value("A2C Farmer Profile", {"user": self.farmer_user}, "name")
		profile_doc = frappe.get_doc("A2C Farmer Profile", profile_name)
		self.assertEqual(profile_doc.first_name, "Dynamic")
		self.assertEqual(profile_doc.last_name, "TestFarmer")

		# Verify get_basic_profile returns standard fields AND dynamic farmer_data
		frappe.set_user(self.farmer_user)
		basic_res = get_basic_profile(include_consent_data=1)
		self.assertEqual(basic_res["status"], "success")
		self.assertEqual(basic_res["data"]["first_name"], "Dynamic")
		self.assertIn("farmer_data", basic_res["data"])
		self.assertIn("Custom Dynamic Field", json.dumps(basic_res["data"]["farmer_data"]))

		# Create a loan application for this farmer and verify get_full_profile
		frappe.set_user("Administrator")
		app = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Self Service",
				"farmer_profile": profile_name,
				"bank": self.bank_1.name,
				"loan_product": self.prod_1.name,
				"requested_amount": 5000,
				"loan_amount": 5000,
				"consent_id": consent_req.name,
				"status": "In Transition",
				"stage_id": self.stages_bank_1["Submitted"].stage_id,
				"stage_label": "Submitted",
				"current_step": 1,
				"first_name": profile_doc.first_name,
				"last_name": profile_doc.last_name,
				"phone_number": profile_doc.phone_number,
				"region": profile_doc.region,
				"owner": self.farmer_user,
			}
		).insert(ignore_permissions=True)

		frappe.set_user(self.farmer_user)
		full_res = get_full_profile(application_id=app.name)
		self.assertEqual(full_res["status"], "success")
		self.assertEqual(full_res["data"]["first_name"], "Dynamic")
		self.assertIn("farmer_data", full_res["data"])
		self.assertIn("Soil Mineral Analysis", json.dumps(full_res["data"]["farmer_data"]))

		# Cleanup. The profile is a class fixture: restore the fields the webhook
		# overwrote (including consent_id, which would otherwise dangle at the
		# consent request deleted below) rather than dropping the doc.
		frappe.set_user("Administrator")
		frappe.delete_doc("A2C Loan Application", app.name, force=True)
		frappe.db.set_value(
			"A2C Farmer Profile",
			profile_name,
			profile_snapshot,
		)
		frappe.delete_doc("A2C Consent Request", consent_req.name, force=True)
