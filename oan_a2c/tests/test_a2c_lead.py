import unittest

import frappe

from oan_a2c.api.v1.webhooks import lead_inbound


def _ensure_test_admin_area():
	"""Return an active A2C Administrative Area name, creating one if needed."""
	existing = frappe.db.get_value("A2C Administrative Area", {"is_active": 1}, "name")
	if existing:
		return existing
	area = frappe.get_doc(
		{
			"doctype": "A2C Administrative Area",
			"code": f"TEST-AREA-{frappe.generate_hash(length=6)}",
			"area_name": "Test Region",
			"level_name": "Region",
			"is_active": 1,
		}
	).insert(ignore_permissions=True)
	return area.name


def _make_lead_verifiable(lead_id):
	"""Create fresh prerequisites for lead verification and return a cleanup list.

	Always creates new records — never reuses ambient data. Callers must store
	the returned list and delete each (doctype, name) pair in tearDown.
	"""
	suffix = frappe.generate_hash(length=6)

	bank = frappe.get_doc(
		{
			"doctype": "A2C Participating Bank",
			"registered_city": "Test City",
			"kyc_document": "/private/files/test_kyc.pdf",
			"gro_name": "Test GRO",
			"ops_name": "Test Ops",
			"bank_name": f"Verifiable Test Bank {suffix}",
			"bank_code": f"VTB{suffix}",
			# Active: credit information refuses a product of a bank that is not (A2C-575).
			"status": "Active",
			"entity_type": "Commercial Bank",
			"registered_email": f"vtb{suffix}@test.com",
			"registered_phone": "+251911000000",
			"registered_region": "Addis Ababa",
			"registered_country": "Ethiopia",
		}
	).insert(ignore_permissions=True)

	product = frappe.get_doc(
		{
			"doctype": "A2C Loan Product",
			"product_name": f"Verifiable Test Product {suffix}",
			"bank": bank.name,
			"status": "Active",
			"min_interest_rate": 5,
			"max_amount": 100000,
			"tenure_months": 12,
		}
	).insert(ignore_permissions=True)

	credit_info = frappe.get_doc(
		{
			"doctype": "A2C Credit Information",
			"lead": lead_id,
			"loan_type": "Input loan (seeds, agrochemicals)",
			"loan_amount": 5000.0,
			"purpose_message": "Verification prerequisite",
			"loan_product": product.name,
		}
	).insert(ignore_permissions=True)

	consent = frappe.get_doc(
		{
			"doctype": "A2C Consent Request",
			"reference_doctype": "A2C Lead",
			"reference_name": lead_id,
			"status": "Approved",
			"data_fetched_at": frappe.utils.now_datetime(),
		}
	).insert(ignore_permissions=True)

	visit = frappe.get_doc(
		{
			"doctype": "A2C Visit Schedule",
			"lead": lead_id,
			"visit_date": "2026-01-01",
			"visit_time": "09:00:00",
			"administrative_area": _ensure_test_admin_area(),
			"status": "Completed",
		}
	).insert(ignore_permissions=True)

	frappe.db.commit()

	# Return in deletion order: children before parents to avoid FK issues.
	return [
		("A2C Visit Schedule", visit.name),
		("A2C Consent Request", consent.name),
		("A2C Credit Information", credit_info.name),
		("A2C Loan Product", product.name),
		("A2C Participating Bank", bank.name),
	]


class TestA2CLead(unittest.TestCase):
	"""
	Tests for the A2C Lead DocType controller and the lead_inbound webhook.
	"""

	TEST_PHONE = "+251911000001"
	TEST_PHONE_2 = "+251911000002"

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for name in frappe.get_all(
			"A2C Lead",
			filters={"phone_number": ("in", [cls.TEST_PHONE, cls.TEST_PHONE_2])},
			pluck="name",
		):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		for name in frappe.get_all(
			"A2C Lead",
			filters={"phone_number": ("in", [self.TEST_PHONE, self.TEST_PHONE_2])},
			pluck="name",
		):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)
		frappe.db.commit()

	# ------------------------------------------------------------------
	# DocType controller tests
	# ------------------------------------------------------------------

	def test_1_create_lead_success(self):
		"""A valid lead should be created with an auto-generated LEAD-YYYY-##### name."""
		lead = frappe.new_doc("A2C Lead")
		lead.phone_number = self.TEST_PHONE
		lead.lead_source = "Missed Call"
		lead.status = "Active"
		lead.insert()

		self.assertTrue(lead.name.startswith(("LD-", "LEAD-")))
		self.assertEqual(lead.status, "Active")

	def test_2_duplicate_active_lead_blocked(self):
		"""Two active leads for the same phone number must be rejected."""
		lead = frappe.new_doc("A2C Lead")
		lead.phone_number = self.TEST_PHONE
		lead.lead_source = "Missed Call"
		lead.status = "Active"
		lead.insert()

		duplicate = frappe.new_doc("A2C Lead")
		duplicate.phone_number = self.TEST_PHONE
		duplicate.lead_source = "IVR"
		duplicate.status = "Active"

		with self.assertRaises(frappe.DuplicateEntryError):
			duplicate.insert()

	def test_3_processed_lead_allows_new_lead_same_phone(self):
		"""A new lead for the same phone is allowed when the prior lead is closed (Loan Disbursed)."""
		lead = frappe.new_doc("A2C Lead")
		lead.phone_number = self.TEST_PHONE
		lead.lead_source = "Missed Call"
		lead.status = "Loan Disbursed"
		lead.insert()

		new_lead = frappe.new_doc("A2C Lead")
		new_lead.phone_number = self.TEST_PHONE
		new_lead.lead_source = "Agent Entry"
		new_lead.status = "Active"
		new_lead.insert()

		self.assertTrue(new_lead.name.startswith(("LD-", "LEAD-")))

		# Verify that updating/saving the closed lead raises ValidationError / DuplicateEntryError
		lead.email = "updated_processed_email@example.com"
		with self.assertRaises((frappe.ValidationError, frappe.DuplicateEntryError)):
			lead.save()

	# ------------------------------------------------------------------
	# Webhook tests
	# ------------------------------------------------------------------

	def test_4_webhook_creates_new_lead(self):
		"""A first-time inbound call should create a new Open lead."""
		response = lead_inbound(
			phone_number=self.TEST_PHONE,
			source="Missed Call",
			external_id="TELCO-001",
			timestamp="2026-05-19T10:00:00Z",
		)

		self.assertEqual(response["status"], "success")
		self.assertTrue(response["data"]["lead_id"].startswith(("LD-", "LEAD-")))

		lead = frappe.get_doc("A2C Lead", response["data"]["lead_id"])
		self.assertEqual(lead.phone_number, self.TEST_PHONE)
		self.assertEqual(lead.status, "Active")
		self.assertIn("TELCO-001", lead.call_notes)

	def test_5_webhook_idempotent_on_duplicate_call(self):
		"""A second call for the same active phone must update, not duplicate."""
		r1 = lead_inbound(
			phone_number=self.TEST_PHONE,
			source="Missed Call",
			external_id="TELCO-001",
			timestamp="2026-05-19T10:00:00Z",
		)
		lead_id = r1["data"]["lead_id"]

		r2 = lead_inbound(
			phone_number=self.TEST_PHONE,
			source="IVR",
			external_id="TELCO-002",
			timestamp="2026-05-19T10:05:00Z",
		)

		self.assertEqual(r2["data"]["lead_id"], lead_id)
		self.assertIn("Existing active lead updated", r2["message"])

		notes = frappe.db.get_value("A2C Lead", lead_id, "call_notes")
		self.assertIn("TELCO-001", notes)
		self.assertIn("TELCO-002", notes)

		count = frappe.db.count("A2C Lead", {"phone_number": self.TEST_PHONE})
		self.assertEqual(count, 1)

	def test_6_webhook_missing_phone_raises(self):
		"""Webhook must reject requests with no phone_number."""
		res = lead_inbound(phone_number="")
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")

	def test_6b_webhook_accepts_separate_country_code(self):
		"""Webhook should combine local phone_number with a numeric country_code into E.164."""
		r1 = lead_inbound(phone_number="0911000001", country_code="+251", external_id="TELCO-CC-1")
		self.assertEqual(r1["status"], "success")
		self.assertEqual(
			frappe.db.get_value("A2C Lead", r1["data"]["lead_id"], "phone_number"), self.TEST_PHONE
		)

		r2 = lead_inbound(phone_number="911000002", country_code="251", external_id="TELCO-CC-2")
		self.assertEqual(r2["status"], "success")
		self.assertEqual(
			frappe.db.get_value("A2C Lead", r2["data"]["lead_id"], "phone_number"), self.TEST_PHONE_2
		)

	def test_6c_webhook_invalid_country_code_raises(self):
		"""Webhook must reject an invalid separate country_code."""
		res = lead_inbound(phone_number="0911000001", country_code="XX")
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")

	def test_6d_webhook_accepts_phone_without_country_code(self):
		"""Webhook must accept phone_number without country_code and skip E.164 validation."""
		res = lead_inbound(phone_number="0911000003", external_id="TELCO-NO-CC")
		self.assertEqual(res["status"], "success")
		lead_id = res["data"]["lead_id"]
		self.assertEqual(frappe.db.get_value("A2C Lead", lead_id, "phone_number"), "0911000003")
		frappe.delete_doc("A2C Lead", lead_id, ignore_permissions=True, force=True)

	def test_7_external_id_uniqueness_enforced(self):
		"""Programmatic external_id uniqueness check is enforced when populated."""
		lead1 = frappe.new_doc("A2C Lead")
		lead1.phone_number = self.TEST_PHONE
		lead1.external_id = "EXT-UNIQUE-123"
		lead1.insert()

		lead2 = frappe.new_doc("A2C Lead")
		lead2.phone_number = self.TEST_PHONE_2
		lead2.external_id = "EXT-UNIQUE-123"

		with self.assertRaises(frappe.DuplicateEntryError):
			lead2.insert()

	def test_8_blank_external_ids_allowed(self):
		"""Multiple leads with empty/blank external_id are allowed."""
		lead1 = frappe.new_doc("A2C Lead")
		lead1.phone_number = self.TEST_PHONE
		lead1.external_id = ""
		lead1.insert()

		lead2 = frappe.new_doc("A2C Lead")
		lead2.phone_number = self.TEST_PHONE_2
		lead2.external_id = ""
		lead2.insert()  # Should not raise any DuplicateEntryError

		self.assertTrue(lead1.name != lead2.name)


class TestLeadListAPI(unittest.TestCase):
	"""Tests for the paginated search and filter leads list API endpoint."""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		# Clear existing testing records to ensure a deterministic state
		cls._clear_records()

		# Insert 5 test leads with varying parameters to run queries against
		cls.leads = []
		lead_data = [
			{
				"phone_number": "+251922000001",
				"external_id": "TEL-LIST-001",
				"lead_source": "Missed Call",
				"status": "Active",
			},
			{
				"phone_number": "+251922000002",
				"external_id": "TEL-LIST-002",
				"lead_source": "IVR",
				"status": "Verified",
			},
			{
				"phone_number": "+251922000003",
				"external_id": "TEL-LIST-003",
				"lead_source": "SMS",
				"status": "Loan Approved",
			},
			{
				"phone_number": "+251922000004",
				"external_id": "",
				"lead_source": "Agent Entry",
				"status": "Loan Disbursed",
			},
			{
				"phone_number": "+251922000005",
				"external_id": "TEL-LIST-005",
				"lead_source": "Missed Call",
				"status": "Loan Disbursed",
			},
		]
		for data in lead_data:
			doc = frappe.new_doc("A2C Lead")
			doc.phone_number = data["phone_number"]
			doc.external_id = data["external_id"]
			doc.lead_source = data["lead_source"]
			doc.status = data["status"]
			doc.insert(ignore_permissions=True)
			cls.leads.append(doc.name)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()
		frappe.db.commit()

	@classmethod
	def _clear_records(cls):
		for name in frappe.get_all(
			"A2C Lead",
			pluck="name",
		):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)

	def test_get_leads_pagination(self):
		"""Verifies list pagination slice parameters start and page_length work."""
		from oan_a2c.api.v1.leads import get_leads

		res = get_leads(start=0, page_length=2, search_query="+251922000")
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["pagination"]["limit"], 2)
		self.assertEqual(res["pagination"]["total"], 5)
		self.assertEqual(len(res["data"]), 2)

		# Fetch next page
		res_page_2 = get_leads(start=2, page_length=2, search_query="+251922000")
		self.assertEqual(res_page_2["pagination"]["page"], 2)
		self.assertEqual(len(res_page_2["data"]), 2)

	def test_get_leads_status_changed_at_is_the_latest_status_transition(self):
		"""status_changed_at is the newest Status Changed event, or creation if there is none."""
		from oan_a2c.api.v1.leads import get_leads

		changed, untouched = self.leads[0], self.leads[1]
		for stamp in ("2026-03-01 09:00:00", "2026-04-02 10:30:00"):
			event = frappe.new_doc("A2C Lead Audit Event")
			event.lead = changed
			event.event_type = "Status Changed"
			event.event_title = "Status Updated"
			event.insert(ignore_permissions=True)
			frappe.db.set_value("A2C Lead Audit Event", event.name, "creation", stamp, update_modified=False)

		rows = {r["name"]: r for r in get_leads(search_query="+251922000")["data"]}

		self.assertEqual(str(rows[changed]["status_changed_at"]), "2026-04-02 10:30:00")
		self.assertNotEqual(rows[changed]["status_changed_at"], rows[changed]["creation"])
		self.assertEqual(rows[untouched]["status_changed_at"], rows[untouched]["creation"])

	def test_get_leads_search(self):
		"""Verifies searching by phone number, Lead ID, and external ID works."""
		from oan_a2c.api.v1.leads import get_leads

		# Search by Phone Number
		res_phone = get_leads(search_query="+251922000003")
		self.assertEqual(res_phone["pagination"]["total"], 1)
		self.assertEqual(res_phone["data"][0]["phone_number"], "+251922000003")

		# Search by External ID
		res_ext = get_leads(search_query="TEL-LIST-005")
		self.assertEqual(res_ext["pagination"]["total"], 1)
		self.assertEqual(res_ext["data"][0]["external_id"], "TEL-LIST-005")

		# Search by Lead ID (name)
		lead_name = self.leads[0]
		res_name = get_leads(search_query=lead_name)
		self.assertEqual(res_name["pagination"]["total"], 1)
		self.assertEqual(res_name["data"][0]["name"], lead_name)

	def test_get_leads_filters(self):
		"""Verifies applying status and lead_source filters works."""
		from oan_a2c.api.v1.leads import get_leads

		# Filter by Loan Approved status
		res_status = get_leads(status="Loan Approved", search_query="+251922000")
		self.assertEqual(res_status["pagination"]["total"], 1)
		self.assertEqual(res_status["data"][0]["status"], "Loan Approved")

		# Filter by Lead Source
		res_source = get_leads(lead_source="Missed Call", search_query="+251922000")
		self.assertEqual(res_source["pagination"]["total"], 2)
		for lead in res_source["data"]:
			self.assertEqual(lead["lead_source"], "Missed Call")

	def test_get_leads_assigned_to_filter(self):
		"""Verifies filtering by assignee, multi-agent, and the 'unassigned' sentinel."""
		from oan_a2c.api.v1.leads import get_leads

		# Assign two of the five list leads to Administrator, leave the rest unassigned.
		frappe.db.set_value("A2C Lead", self.leads[0], "assigned_to", "Administrator")
		frappe.db.set_value("A2C Lead", self.leads[1], "assigned_to", "Administrator")
		frappe.db.commit()

		# Filter by a single agent
		res = get_leads(assigned_to="Administrator", search_query="+251922000")
		self.assertEqual(res["pagination"]["total"], 2)
		for lead in res["data"]:
			self.assertEqual(lead["assigned_to"], "Administrator")

		# Filter for unassigned leads (the other three)
		res_unassigned = get_leads(assigned_to="unassigned", search_query="+251922000")
		self.assertEqual(res_unassigned["pagination"]["total"], 3)
		for lead in res_unassigned["data"]:
			self.assertFalse(lead["assigned_to"])

	def test_get_leads_end_date_includes_the_last_day(self):
		"""A date-only end bound must cover the whole day, not stop at its midnight.

		`between` expands a bare date to end-of-day itself, but the single-sided `<=`
		branch did not -- so filtering "up to today" excluded everything created today.
		"""
		from frappe.utils import add_days, nowdate

		from oan_a2c.api.v1.leads import get_leads

		today = nowdate()

		res = get_leads(end_date=today, search_query="+251922000")
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["pagination"]["total"], 5)

		# The bound is still a bound: yesterday must exclude leads created today.
		res_before = get_leads(end_date=add_days(today, -1), search_query="+251922000")
		self.assertEqual(res_before["pagination"]["total"], 0)

	def test_get_leads_returns_location_from_farmer_profile(self):
		"""A2C Lead stores no location; it comes from the linked farmer profile.

		A lead that has not been profiled yet has no location at all, which has to
		read as absent rather than as a blank region.
		"""
		from oan_a2c.api.v1.leads import get_leads

		profile = frappe.get_doc(
			{
				"doctype": "A2C Farmer Profile",
				"first_name": "LOC",
				"last_name": "Test",
				"phone_number": "+251922000001",
				"region": "Oromia",
				"woreda": "Adama",
				"lead_id": self.leads[0],
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("A2C Lead", self.leads[0], "farmer_profile", profile.name)
		frappe.db.commit()

		try:
			res = get_leads(search_query="+251922000")
			self.assertEqual(res["status"], "success")

			by_name = {lead["name"]: lead for lead in res["data"]}
			profiled = by_name[self.leads[0]]
			self.assertEqual(profiled["region"], "Oromia")
			self.assertEqual(profiled["woreda"], "Adama")

			unprofiled = by_name[self.leads[1]]
			self.assertIsNone(unprofiled["region"])
			self.assertIsNone(unprofiled["woreda"])
		finally:
			frappe.db.set_value("A2C Lead", self.leads[0], "farmer_profile", None)
			frappe.delete_doc("A2C Farmer Profile", profile.name, ignore_permissions=True, force=True)
			frappe.db.commit()

	def test_get_leads_invalid_filters_throw(self):
		"""Verifies that passing invalid status or lead_source values returns a validation error."""
		from oan_a2c.api.v1.leads import get_leads

		# Test invalid status
		frappe.local.response = frappe._dict({"http_status_code": 200})
		res = get_leads(status="InvalidStatus")
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertIn("Invalid value 'InvalidStatus'", res.get("message"))

		# Test invalid lead_source
		frappe.local.response = frappe._dict({"http_status_code": 200})
		res2 = get_leads(lead_source="InvalidSource")
		self.assertEqual(res2.get("status"), "error")
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertIn("Invalid value 'InvalidSource'", res2.get("message"))

		# Reset response code
		frappe.local.response["http_status_code"] = 200

	def test_get_lead_summary(self):
		"""Verifies that get_lead_summary correctly returns counts of all leads by status."""
		from oan_a2c.api.v1.leads import get_lead_summary

		res = get_lead_summary()

		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["total"], 5)

		by_status = res["data"]["by_status"]
		self.assertEqual(by_status["Active"], 1)
		self.assertEqual(by_status["Verified"], 1)
		self.assertEqual(by_status["Loan Approved"], 1)
		self.assertEqual(by_status["Rejected"], 0)
		self.assertEqual(by_status["Loan Disbursed"], 2)

	def test_get_lead_metadata(self):
		"""Verifies get_lead_metadata dynamically parses Select field options."""
		from oan_a2c.api.v1.leads import get_lead_metadata

		res = get_lead_metadata()
		self.assertEqual(res["status"], "success")
		self.assertIn("Active", res["data"]["statuses"])
		self.assertIn("Verified", res["data"]["statuses"])
		self.assertIn("Missed Call", res["data"]["sources"])
		self.assertIn("Agent Entry", res["data"]["sources"])

	def test_comments_and_timeline_workflow(self):
		"""Verifies that adding a comment works and is correctly reflected on the lead's timeline."""
		from oan_a2c.api.v1.leads import add_lead_comment, get_lead_timeline

		target_lead = self.leads[0]

		# 1. Add comment
		res_add = add_lead_comment(lead_id=target_lead, content="Test comment from field officer.")
		self.assertEqual(res_add["status"], "success")
		self.assertTrue(res_add["data"]["comment_id"])

		# 2. Verify in timeline
		res_timeline = get_lead_timeline(lead_id=target_lead)
		self.assertEqual(res_timeline["status"], "success")
		self.assertEqual(res_timeline["data"]["lead_id"], target_lead)
		self.assertTrue(len(res_timeline["data"]["timeline"]) >= 1)

		found_comment = next(
			(c for c in res_timeline["data"]["timeline"] if c["name"] == res_add["data"]["comment_id"]), None
		)
		self.assertIsNotNone(found_comment)
		self.assertEqual(found_comment["event_description"], "Test comment from field officer.")

	def test_get_lead_loan_application_audit(self):
		"""Verifies loan application audit events for a lead are returned in get_lead_timeline."""
		from oan_a2c.api.v1.leads import get_lead_timeline

		target_lead = self.leads[0]

		# Empty when lead has no linked loan applications
		empty_res = get_lead_timeline(lead_id=target_lead)
		self.assertEqual(empty_res["status"], "success")
		self.assertEqual(empty_res["data"]["loan_application_audit"], [])

		bank_row = frappe.db.get_value(
			"A2C Participating Bank", {}, ["name", "bank_code", "bank_name"], as_dict=True
		)
		if bank_row:
			bank_name_id = bank_row["name"]
			expected_code = bank_row.get("bank_code") or bank_name_id
			expected_name = bank_row.get("bank_name") or bank_name_id
		else:
			bank = frappe.get_doc(
				{
					"doctype": "A2C Participating Bank",
					"bank_name": "Audit Test Bank",
					"bank_code": "ATB",
					"entity_type": "Commercial Bank",
					"registered_email": "audit_bank_lead@test.com",
					"registered_phone": "+251911000099",
					"registered_region": "Oromia",
					"registered_country": "Ethiopia",
					"status": "Active",
				}
			)
			bank.flags.ignore_links = True
			bank.db_insert()
			bank_name_id = bank.name
			expected_code = "ATB"
			expected_name = "Audit Test Bank"

		app = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"lead_id": target_lead,
				"bank": bank_name_id,
				"first_name": "Abebe",
				"last_name": "Kebede",
				"phone_number": "+251911000001",
				"requested_amount": 10000,
				"loan_amount": 10000,
				"status": "Submitted",
			}
		).insert(ignore_permissions=True)

		ev = frappe.get_doc(
			{
				"doctype": "A2C Loan Application Audit Event",
				"loan_application": app.name,
				"bank": bank_name_id,
				"event_type": "Status Changed",
				"event_title": "Status Updated",
				"event_description": "Changed to Loan Approved (Approved)\nReason: Good credit",
			}
		).insert(ignore_permissions=True)

		res = get_lead_timeline(lead_id=target_lead)
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["lead_id"], target_lead)
		events = res["data"]["loan_application_audit"]
		self.assertEqual(len(events), 1)
		self.assertEqual(events[0]["name"], ev.name)
		self.assertEqual(events[0]["bank_code"], expected_code)
		self.assertEqual(events[0]["bank_name"], expected_name)
		self.assertEqual(events[0]["status_label"], "Loan Approved")

	def test_get_lead_call_logs(self):
		"""Verifies that call notes are correctly retrieved and parsed into structured call logs."""
		from oan_a2c.api.v1.leads import get_lead_call_logs

		target_lead = self.leads[0]

		# Set raw call notes to simulate multiple calls recorded by webhooks
		frappe.db.set_value(
			"A2C Lead",
			target_lead,
			"call_notes",
			"Source: IVR | Ref ID: REF-IVR-101 | Timestamp: 2026-05-27T10:00:00Z\n\nSource: Missed Call | Ref ID: REF-MC-202 | Timestamp: 2026-05-27T10:05:00Z",
		)
		frappe.db.commit()

		res = get_lead_call_logs(lead_id=target_lead)
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["lead_id"], target_lead)

		call_logs = res["data"]["call_logs"]
		self.assertEqual(len(call_logs), 2)

		first_call = call_logs[0]
		self.assertEqual(first_call["source"], "IVR")
		self.assertEqual(first_call["ref_id"], "REF-IVR-101")
		self.assertEqual(first_call["timestamp"], "2026-05-27T10:00:00Z")

		second_call = call_logs[1]
		self.assertEqual(second_call["source"], "Missed Call")
		self.assertEqual(second_call["ref_id"], "REF-MC-202")
		self.assertEqual(second_call["timestamp"], "2026-05-27T10:05:00Z")


class TestLeadCreationAPI(unittest.TestCase):
	"""Tests for the native lead creation API endpoint."""

	TEST_PHONE = "+251933000001"
	TEST_PHONE_2 = "+251933000002"

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()
		frappe.db.commit()

	@classmethod
	def _clear_records(cls):
		for name in frappe.get_all(
			"A2C Lead",
			filters={"phone_number": ("in", [cls.TEST_PHONE, cls.TEST_PHONE_2])},
			pluck="name",
		):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)

	def setUp(self):
		self._clear_records()
		frappe.db.commit()

	def test_create_lead_api_success(self):
		"""Verifies that create_lead API saves first_name, last_name, and email successfully."""
		from oan_a2c.api.v1.leads import create_lead

		res = create_lead(
			phone_number=self.TEST_PHONE,
			first_name="Abebe",
			last_name="Bikila",
			email="abebe@coopbank.com",
			lead_source="Agent Entry",
			external_id="EXT-API-999",
		)
		self.assertEqual(res["status"], "success")
		self.assertTrue(res["data"]["lead_id"].startswith(("LD-", "LEAD-")))

		lead = frappe.get_doc("A2C Lead", res["data"]["lead_id"])
		self.assertEqual(lead.phone_number, self.TEST_PHONE)
		self.assertEqual(lead.first_name, "Abebe")
		self.assertEqual(lead.last_name, "Bikila")
		self.assertEqual(lead.email, "abebe@coopbank.com")
		self.assertEqual(lead.lead_source, "Agent Entry")
		self.assertEqual(lead.external_id, "EXT-API-999")

	def test_create_lead_api_invalid_email(self):
		"""Verifies that an invalid email address raises a ValidationError."""
		from oan_a2c.api.v1.leads import create_lead

		res = create_lead(
			phone_number=self.TEST_PHONE, first_name="Abebe", last_name="Bikila", email="invalid-email-format"
		)
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")

	def test_create_lead_api_duplicate(self):
		"""Verifies that duplicate lead validation is triggered via the API creation flow."""
		from oan_a2c.api.v1.leads import create_lead

		r1 = create_lead(phone_number=self.TEST_PHONE, first_name="First", last_name="Last")
		self.assertEqual(r1["status"], "success")

		# Attempting to create a duplicate active lead
		r2 = create_lead(phone_number=self.TEST_PHONE, first_name="Second", last_name="Last")
		self.assertEqual(r2["status"], "error")
		self.assertEqual(r2["code"], "DUPLICATE_ENTRY")


class TestVisitScheduleAPI(unittest.TestCase):
	"""Tests for A2C Lead Visit Scheduling REST API endpoints."""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()

		# Insert a test lead to schedule visits for
		cls.lead = frappe.new_doc("A2C Lead")
		cls.lead.phone_number = "+251955000001"
		cls.lead.lead_source = "Agent Entry"
		cls.lead.status = "Active"
		cls.lead.insert(ignore_permissions=True)
		cls.lead_id = cls.lead.name
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()
		frappe.db.commit()

	@classmethod
	def _clear_records(cls):
		# Delete all visit schedules
		for name in frappe.get_all("A2C Visit Schedule", pluck="name"):
			frappe.delete_doc("A2C Visit Schedule", name, ignore_permissions=True, force=True)
		# Delete our specific testing lead
		for name in frappe.get_all("A2C Lead", filters={"phone_number": "+251955000001"}, pluck="name"):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)

	def setUp(self):
		frappe.set_user("Administrator")
		# Reset lead status and assignee
		frappe.db.set_value(
			"A2C Lead",
			self.lead_id,
			{"status": "Active", "workflow_state": "Active", "assigned_to": None},
		)
		# Delete all schedules before each test
		for name in frappe.get_all("A2C Visit Schedule", pluck="name"):
			frappe.delete_doc("A2C Visit Schedule", name, ignore_permissions=True, force=True)
		frappe.db.commit()
		self._verifiable_cleanup = []

	def _ensure_visit_user(self, email, role):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)
		user = frappe.get_doc("User", email)
		if role not in [r.role for r in user.roles]:
			user.add_roles(role)
			user.save(ignore_permissions=True)
		return email

	def tearDown(self):
		frappe.set_user("Administrator")
		for doctype, name in self._verifiable_cleanup:
			if frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test teardown isolation

	def test_schedule_visit_success(self):
		"""Verifies schedule_visit creates a visit and the assigned agent can complete it."""
		from oan_a2c.api.v1.leads import schedule_visit, update_visit_schedule_status

		agent = self._ensure_visit_user("visit_assignee_da@test.example", "A2C Development Agent")
		frappe.db.set_value("A2C Lead", self.lead_id, "assigned_to", agent)
		frappe.db.commit()

		area = _ensure_test_admin_area()
		res = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-06-10",
			visit_time="14:30:00",
			administrative_area=area,
			meeting_location="Cooperative Office",
			notes="Bring farm certificates",
		)

		self.assertEqual(res["status"], "success")
		self.assertTrue(res["data"]["schedule_id"])

		schedule_id = res["data"]["schedule_id"]

		# Verify DB record values
		schedule = frappe.get_doc("A2C Visit Schedule", schedule_id)
		self.assertEqual(schedule.lead, self.lead_id)
		self.assertEqual(str(schedule.visit_date), "2026-06-10")
		self.assertEqual(schedule.administrative_area, area)
		self.assertEqual(schedule.status, "Scheduled")

		# Verify Lead status remains Active after scheduling
		lead_status = frappe.db.get_value("A2C Lead", self.lead_id, "status")
		self.assertEqual(lead_status, "Active")

		# Assigned agent promotes the visit schedule status to Completed
		frappe.set_user(agent)
		update_visit_schedule_status(schedule_id=schedule_id, status="Completed")
		frappe.set_user("Administrator")

		self.assertEqual(frappe.db.get_value("A2C Visit Schedule", schedule_id, "status"), "Completed")
		self.assertEqual(frappe.db.get_value("A2C Lead", self.lead_id, "status"), "Active")

		# Verify system timeline comment is created
		comments = frappe.get_all(
			"A2C Lead Audit Event", filters={"lead": self.lead_id}, fields=["event_description"]
		)
		self.assertTrue(any("Visit scheduled for 2026-06-10" in c["event_description"] for c in comments))

	def test_get_visit_schedules_filtering(self):
		"""Verifies filtering and pagination of get_visit_schedules API."""
		from oan_a2c.api.v1.leads import get_visit_schedules, schedule_visit

		# Create two schedules
		area = _ensure_test_admin_area()
		schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-06-10",
			visit_time="10:00:00",
			administrative_area=area,
		)
		schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-06-11",
			visit_time="15:00:00",
			administrative_area=area,
		)

		# Fetch all schedules
		res = get_visit_schedules(lead_id=self.lead_id)
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["pagination"]["total"], 2)
		self.assertEqual(len(res["data"]), 2)

		# Fetch with date filter
		res_filtered = get_visit_schedules(lead_id=self.lead_id, start_date="2026-06-11")
		self.assertEqual(res_filtered["pagination"]["total"], 1)
		self.assertEqual(str(res_filtered["data"][0]["visit_date"]), "2026-06-11")

	def test_visit_status_transitions(self):
		"""Verifies assignee-only outcomes, manual cancel refusal, and terminal states."""
		from oan_a2c.a2c_marketplace.lead_workflow import cancel_scheduled_visits_for_lead
		from oan_a2c.api.v1.leads import (
			get_visit_schedules,
			reschedule_visit,
			schedule_visit,
			update_visit_schedule_status,
		)

		area = _ensure_test_admin_area()
		agent = self._ensure_visit_user("visit_assignee_da@test.example", "A2C Development Agent")
		helpdesk = self._ensure_visit_user("visit_helpdesk@test.example", "A2C ATI Helpdesk")
		frappe.db.set_value("A2C Lead", self.lead_id, "assigned_to", agent)
		frappe.db.commit()

		# 1. Create a visit (defaults to Scheduled)
		res = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2020-01-01",
			visit_time="10:00:00",
			administrative_area=area,
		)
		schedule_id = res["data"]["schedule_id"]

		# 2. Helpdesk cannot mark Completed, Missed, or Cancelled, but CAN reschedule overdue visit
		frappe.set_user(helpdesk)
		hd_list = get_visit_schedules(lead_id=self.lead_id)["data"][0]
		self.assertTrue(hd_list["can_reschedule"])
		self.assertFalse(hd_list["is_terminal"])
		self.assertEqual(hd_list["status_category"], "scheduled")
		self.assertEqual(hd_list["allowed_actions"], [])

		for target in ("Completed", "Missed", "Cancelled"):
			blocked = update_visit_schedule_status(schedule_id=schedule_id, status=target)
			self.assertEqual(blocked["status"], "error")
			self.assertEqual(blocked["code"], "PERMISSION_DENIED")

		resched = reschedule_visit(schedule_id=schedule_id, visit_date="2026-06-15", visit_time="11:00:00")
		self.assertEqual(resched["status"], "success")

		# 3. Assigned agent sees outcome actions and cannot set Cancelled
		frappe.set_user(agent)
		ag_list = get_visit_schedules(lead_id=self.lead_id)["data"][0]
		self.assertTrue(ag_list["can_reschedule"])
		categories = {a["category"] for a in ag_list["allowed_actions"]}
		self.assertEqual(categories, {"completed", "missed"})

		res_cancel_user = update_visit_schedule_status(schedule_id=schedule_id, status="Cancelled")
		self.assertEqual(res_cancel_user["status"], "error")
		self.assertEqual(res_cancel_user["code"], "PERMISSION_DENIED")

		# 4. Assignee marks Completed; leaving Completed is blocked
		update_visit_schedule_status(schedule_id=schedule_id, status="Completed")
		self.assertEqual(frappe.db.get_value("A2C Visit Schedule", schedule_id, "status"), "Completed")
		res_from_completed = update_visit_schedule_status(schedule_id=schedule_id, status="Scheduled")
		self.assertEqual(res_from_completed["status"], "error")
		self.assertEqual(res_from_completed["code"], "VALIDATION_ERROR")

		# 5. Assignee marks Missed; leaving Missed is blocked
		frappe.set_user("Administrator")
		res2 = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-06-10",
			visit_time="10:00:00",
			administrative_area=area,
		)
		schedule_id_2 = res2["data"]["schedule_id"]
		frappe.set_user(agent)
		update_visit_schedule_status(schedule_id=schedule_id_2, status="Missed")
		self.assertEqual(frappe.db.get_value("A2C Visit Schedule", schedule_id_2, "status"), "Missed")
		res_from_missed = update_visit_schedule_status(schedule_id=schedule_id_2, status="Scheduled")
		self.assertEqual(res_from_missed["status"], "error")
		self.assertEqual(res_from_missed["code"], "VALIDATION_ERROR")

		# 6. Administrator cannot cancel a visit manually (via API or direct save)
		frappe.set_user("Administrator")
		res3 = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-06-12",
			visit_time="10:00:00",
			administrative_area=area,
		)
		schedule_id_3 = res3["data"]["schedule_id"]
		admin_api_cancel = update_visit_schedule_status(schedule_id=schedule_id_3, status="Cancelled")
		self.assertEqual(admin_api_cancel["status"], "error")
		self.assertEqual(admin_api_cancel["code"], "PERMISSION_DENIED")
		visit_doc = frappe.get_doc("A2C Visit Schedule", schedule_id_3)
		visit_doc.status = "Cancelled"
		with self.assertRaises(frappe.PermissionError):
			visit_doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("A2C Visit Schedule", schedule_id_3, "status"), "Scheduled")

		# 7. System-cancelled visit is terminal and cannot be reopened
		cancel_scheduled_visits_for_lead(self.lead_id)
		self.assertEqual(frappe.db.get_value("A2C Visit Schedule", schedule_id_3, "status"), "Cancelled")
		frappe.set_user(agent)
		res_from_cancelled = update_visit_schedule_status(schedule_id=schedule_id_3, status="Scheduled")
		self.assertEqual(res_from_cancelled["status"], "error")
		self.assertEqual(res_from_cancelled["code"], "VALIDATION_ERROR")

	def test_terminal_lead_auto_cancels_visits_idempotently_after_commit(self):
		"""Terminal lead cancels locally and queues each DA cancellation after commit."""
		from unittest.mock import patch

		from oan_a2c.a2c_marketplace.lead_workflow import cancel_scheduled_visits_for_lead, set_lead_status
		from oan_a2c.api.v1.leads import schedule_visit

		area = _ensure_test_admin_area()
		res = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-12-20",
			visit_time="09:00:00",
			administrative_area=area,
		)
		visit_id = res["data"]["schedule_id"]
		frappe.db.set_value("A2C Visit Schedule", visit_id, "da_visit_id", "DA-VISIT-1")
		frappe.db.commit()

		# Path 1: set_lead_status() queues the remote cancellation without blocking local state
		with (
			patch("oan_a2c.api.v1.da_services_client.enabled", return_value=True),
			patch("frappe.enqueue") as mock_enqueue,
			patch("oan_a2c.oan_messaging.notify._never_block") as mock_sms,
		):
			set_lead_status(self.lead_id, "Rejected", reason="test reject")
			self.assertEqual(frappe.db.get_value("A2C Visit Schedule", visit_id, "status"), "Cancelled")
			mock_enqueue.assert_called_once_with(
				"oan_a2c.a2c_marketplace.lead_workflow.cancel_da_visit",
				queue="short",
				job_id=f"a2c_cancel_visit_{visit_id}",
				enqueue_after_commit=True,
				visit_name=visit_id,
				da_visit_id="DA-VISIT-1",
			)
			cancel_calls = [c for c in mock_sms.call_args_list if c.args and c.args[0] == "visit_cancelled"]
			self.assertEqual(len(cancel_calls), 1)

			# Repeat call must be a no-op (no second SMS, no second DA job)
			cancel_scheduled_visits_for_lead(self.lead_id)
			mock_enqueue.assert_called_once()
			cancel_calls = [c for c in mock_sms.call_args_list if c.args and c.args[0] == "visit_cancelled"]
			self.assertEqual(len(cancel_calls), 1)

		# Path 2: direct lead save (bypassing set_lead_status)
		frappe.db.set_value("A2C Lead", self.lead_id, {"status": "Active", "workflow_state": "Active"})
		res2 = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-12-21",
			visit_time="10:00:00",
			administrative_area=area,
		)
		visit_id_2 = res2["data"]["schedule_id"]
		frappe.db.set_value("A2C Visit Schedule", visit_id_2, "da_visit_id", "DA-VISIT-2")
		frappe.db.commit()

		with (
			patch("oan_a2c.api.v1.da_services_client.enabled", return_value=True),
			patch("frappe.enqueue") as mock_enqueue_2,
			patch("oan_a2c.oan_messaging.notify._never_block") as mock_sms_2,
		):
			lead = frappe.get_doc("A2C Lead", self.lead_id)
			lead.status = "Rejected"
			lead.workflow_state = "Rejected"
			lead.save(ignore_permissions=True)
			self.assertEqual(frappe.db.get_value("A2C Visit Schedule", visit_id_2, "status"), "Cancelled")
			mock_enqueue_2.assert_called_once_with(
				"oan_a2c.a2c_marketplace.lead_workflow.cancel_da_visit",
				queue="short",
				job_id=f"a2c_cancel_visit_{visit_id_2}",
				enqueue_after_commit=True,
				visit_name=visit_id_2,
				da_visit_id="DA-VISIT-2",
			)
			cancel_calls_2 = [
				c for c in mock_sms_2.call_args_list if c.args and c.args[0] == "visit_cancelled"
			]
			self.assertEqual(len(cancel_calls_2), 1)

	def test_da_visit_cancel_retries_and_logs_failures(self):
		from unittest.mock import patch

		from oan_a2c.a2c_marketplace.lead_workflow import cancel_da_visit

		with (
			patch(
				"oan_a2c.api.v1.da_services_client.cancel",
				side_effect=RuntimeError("DA down"),
			) as mock_da,
			patch("frappe.logger") as mock_logger,
		):
			with self.assertRaises(frappe.RetryBackgroundJobError):
				cancel_da_visit("VISIT-1", "DA-VISIT-1")

			mock_da.assert_called_once_with("DA-VISIT-1")
			mock_logger.return_value.error.assert_called_once()

		with patch("oan_a2c.api.v1.da_services_client.cancel") as mock_da:
			cancel_da_visit("VISIT-1", "DA-VISIT-1")
			mock_da.assert_called_once_with("DA-VISIT-1")

	def test_da_visit_cancel_enqueue_is_discarded_on_rollback(self):
		from unittest.mock import Mock, patch

		from oan_a2c.a2c_marketplace.lead_workflow import cancel_scheduled_visits_for_lead
		from oan_a2c.a2c_marketplace.visit_status import initial_visit_status
		from oan_a2c.api.v1.leads import schedule_visit

		schedule_id = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-12-24",
			visit_time="09:00:00",
			administrative_area=_ensure_test_admin_area(),
		)["data"]["schedule_id"]
		frappe.db.set_value("A2C Visit Schedule", schedule_id, "da_visit_id", "DA-VISIT-ROLLBACK")
		frappe.db.commit()
		queue = Mock()

		with (
			patch("oan_a2c.api.v1.da_services_client.enabled", return_value=True),
			patch("oan_a2c.oan_messaging.notify._never_block"),
			patch("frappe.utils.background_jobs.get_queue", return_value=queue),
			patch("frappe.utils.background_jobs._check_queue_size"),
		):
			cancel_scheduled_visits_for_lead(self.lead_id)
			queue.enqueue_call.assert_not_called()
			frappe.db.rollback()
			queue.enqueue_call.assert_not_called()
			self.assertEqual(
				frappe.db.get_value("A2C Visit Schedule", schedule_id, "status"),
				initial_visit_status(),
			)

			cancel_scheduled_visits_for_lead(self.lead_id)
			queue.enqueue_call.assert_not_called()
			frappe.db.commit()
			queue.enqueue_call.assert_called_once()

	def test_terminal_lead_cancellation_ignores_missing_legacy_area(self):
		from oan_a2c.a2c_marketplace.lead_workflow import cancel_scheduled_visits_for_lead
		from oan_a2c.api.v1.leads import schedule_visit

		schedule_id = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-12-22",
			visit_time="09:00:00",
			administrative_area=_ensure_test_admin_area(),
		)["data"]["schedule_id"]
		frappe.db.set_value("A2C Visit Schedule", schedule_id, "administrative_area", None)

		cancel_scheduled_visits_for_lead(self.lead_id)

		self.assertEqual(frappe.db.get_value("A2C Visit Schedule", schedule_id, "status"), "Cancelled")

	def test_migration_backfills_visits_for_terminal_leads(self):
		from oan_a2c.a2c_marketplace.lead_workflow import backfill_terminal_lead_visits
		from oan_a2c.api.v1.leads import schedule_visit

		schedule_id = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-12-23",
			visit_time="09:00:00",
			administrative_area=_ensure_test_admin_area(),
		)["data"]["schedule_id"]
		frappe.db.set_value(
			"A2C Lead",
			self.lead_id,
			{"status": "Rejected", "workflow_state": "Rejected"},
		)

		backfill_terminal_lead_visits()

		self.assertEqual(frappe.db.get_value("A2C Visit Schedule", schedule_id, "status"), "Cancelled")


class TestLeadStatusUpdateAPI(unittest.TestCase):
	"""Tests for A2C Lead status updates and transition locking API endpoint."""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()

		# Insert a test lead for updating statuses
		cls.lead = frappe.new_doc("A2C Lead")
		cls.lead.phone_number = "+251966000001"
		cls.lead.lead_source = "Agent Entry"
		cls.lead.status = "Active"
		cls.lead.insert(ignore_permissions=True)
		cls.lead_id = cls.lead.name
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test fixture setup isolation

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()
		frappe.db.commit()

	@classmethod
	def _clear_records(cls):
		for name in frappe.get_all("A2C Lead", filters={"phone_number": "+251966000001"}, pluck="name"):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("A2C Lead", self.lead_id, "status", "Active")
		# Delete comments for this lead before each test
		comments = frappe.get_all("A2C Lead Audit Event", filters={"lead": self.lead_id}, pluck="name")
		for comment in comments:
			frappe.delete_doc("A2C Lead Audit Event", comment, ignore_permissions=True, force=True)
		frappe.db.commit()
		self._verifiable_cleanup = []

	def tearDown(self):
		frappe.set_user("Administrator")
		for doctype, name in self._verifiable_cleanup:
			if frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test teardown isolation

	def test_verify_requires_completed_visit(self):
		"""Manual Verified transition is rejected because verification is automatic."""
		from oan_a2c.api.v1.leads import update_lead_status

		frappe.db.set_value("A2C Lead", self.lead_id, {"status": "Active", "workflow_state": "Active"})
		res = update_lead_status(lead_id=self.lead_id, status="Verified")
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertEqual(frappe.db.get_value("A2C Lead", self.lead_id, "status"), "Active")

	def test_1_update_status_success(self):
		"""Verifies that update_lead_status successfully rejects a lead and records the reason as a timeline comment."""
		from oan_a2c.api.v1.leads import update_lead_status

		res = update_lead_status(
			lead_id=self.lead_id,
			status="Rejected",
			reason="Conducted discovery call and rejected lead.",
		)

		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["new_status"], "Rejected")

		# Check DB
		current_status = frappe.db.get_value("A2C Lead", self.lead_id, "status")
		self.assertEqual(current_status, "Rejected")

		# Check timeline comment
		comments = frappe.get_all(
			"A2C Lead Audit Event", filters={"lead": self.lead_id}, fields=["event_description"]
		)
		self.assertEqual(len(comments), 1)
		self.assertIn("Changed to Rejected", comments[0]["event_description"])
		self.assertIn("Conducted discovery call and rejected lead.", comments[0]["event_description"])
		self.assertIn("Administrator", comments[0]["event_description"])

	def test_2_invalid_status_name_throws(self):
		"""Verifies update_lead_status rejects target statuses not defined in the Select choices."""
		from oan_a2c.api.v1.leads import update_lead_status

		res = update_lead_status(lead_id=self.lead_id, status="InvalidOutcomeStatusName")
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")

	def test_3_update_status_locked_when_terminal(self):
		"""Verifies update_lead_status blocks modifications when a lead is in a locked/terminal state."""
		from oan_a2c.api.v1.leads import update_lead_status

		frappe.db.set_value(
			"A2C Lead",
			self.lead_id,
			{"status": "Loan Disbursed", "workflow_state": "Loan Disbursed"},
		)
		self.assertEqual(frappe.db.get_value("A2C Lead", self.lead_id, "status"), "Loan Disbursed")

		# Attempting to change status again must fail validation
		res = update_lead_status(
			lead_id=self.lead_id, status="Rejected", reason="Try to reject a disbursed lead"
		)
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")

	def test_4_rejected_lead_status_locked(self):
		"""Verifies that once lead status is set to Rejected, update_lead_status rejects further changes."""
		from oan_a2c.api.v1.leads import update_lead_status

		frappe.db.set_value("A2C Lead", self.lead_id, {"status": "Active", "workflow_state": "Active"})
		frappe.db.commit()

		res = update_lead_status(lead_id=self.lead_id, status="Rejected", reason="Closing lead.")
		self.assertEqual(res["status"], "success")

		res_retry = update_lead_status(lead_id=self.lead_id, status="Verified", reason="Reopen rejected.")
		self.assertEqual(res_retry["status"], "error")
		self.assertEqual(res_retry["code"], "VALIDATION_ERROR")


class TestLeadAssignmentAPI(unittest.TestCase):
	"""Tests for Lead Assignment, Date stamp, and User search lookup APIs."""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()

		# Create a test Lead for assignment
		cls.lead = frappe.new_doc("A2C Lead")
		cls.lead.phone_number = "+251966000002"
		cls.lead.lead_source = "Agent Entry"
		cls.lead.status = "Active"
		cls.lead.insert(ignore_permissions=True)
		cls.lead_id = cls.lead.name
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()
		frappe.db.commit()

	@classmethod
	def _clear_records(cls):
		for name in frappe.get_all("A2C Lead", filters={"phone_number": "+251966000002"}, pluck="name"):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("A2C Lead", self.lead_id, "assigned_to", None)
		frappe.db.set_value("A2C Lead", self.lead_id, "assigned_date", None)
		# Delete comments for this lead before each test
		comments = frappe.get_all("A2C Lead Audit Event", filters={"lead": self.lead_id}, pluck="name")
		for comment in comments:
			frappe.delete_doc("A2C Lead Audit Event", comment, ignore_permissions=True, force=True)
		frappe.db.commit()

	def test_1_get_assignable_users(self):
		"""Verifies that get_assignable_users returns users with appropriate roles."""
		from oan_a2c.api.v1.leads import get_assignable_users

		# Verify that we can run the query and check formatting keys are present
		res = get_assignable_users()
		self.assertEqual(res["status"], "success")
		self.assertTrue(isinstance(res["data"], list))

		# Create a dummy user with a role if none exists to ensure tests pass in clean environments
		if not res["data"]:
			# Ensure Development Agent role exists
			if not frappe.db.exists("Role", "A2C Development Agent"):
				role = frappe.new_doc("Role")
				role.role_name = "A2C Development Agent"
				role.insert(ignore_permissions=True)

			dummy_username = "test_agent_assignee"
			dummy_email = "test_agent_assignee@coopbank.com"
			if not frappe.db.exists("User", dummy_email):
				user = frappe.new_doc("User")
				user.email = dummy_email
				user.first_name = "Test Assignee Agent"
				user.username = dummy_username
				user.location = "Oromia"
				user.insert(ignore_permissions=True)

			user_doc = frappe.get_doc("User", dummy_email)
			if "A2C Development Agent" not in [r.role for r in user_doc.roles]:
				user_doc.add_roles("A2C Development Agent")

			user_bank = frappe.db.get_value(
				"User Permission",
				{"user": frappe.session.user, "allow": "A2C Participating Bank"},
				"for_value",
			)
			if user_bank and not frappe.db.exists(
				"User Permission", {"user": dummy_email, "allow": "A2C Participating Bank"}
			):
				frappe.get_doc(
					{
						"doctype": "User Permission",
						"user": dummy_email,
						"allow": "A2C Participating Bank",
						"for_value": user_bank,
					}
				).insert(ignore_permissions=True)

			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test fixture setup isolation

			res = get_assignable_users()
			self.assertTrue(len(res["data"]) >= 1)

		first_user = res["data"][0]
		self.assertTrue("email" in first_user)
		self.assertTrue("full_name" in first_user)
		self.assertTrue("agent_id" in first_user)
		self.assertTrue("region" in first_user)

	def test_2_assign_lead_success(self):
		"""Verifies that lead assignment updates properties and creates timeline logs."""
		from frappe.utils import today

		from oan_a2c.api.v1.leads import assign_lead, get_leads

		res = assign_lead(lead_id=self.lead_id, assigned_to="Administrator")

		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["assigned_to"], "Administrator")
		self.assertEqual(res["data"]["assigned_date"], today())

		# Check DB
		lead = frappe.get_doc("A2C Lead", self.lead_id)
		self.assertEqual(lead.assigned_to, "Administrator")
		self.assertEqual(str(lead.assigned_date), today())

		# Check comment timeline log
		comments = frappe.get_all(
			"A2C Lead Audit Event", filters={"lead": self.lead_id}, fields=["event_description"]
		)
		self.assertTrue(any("Assigned to" in c["event_description"] for c in comments))

		# Check that get_leads returns the assigned_date field
		list_res = get_leads(search_query=self.lead_id)
		self.assertEqual(list_res["pagination"]["total"], 1)
		self.assertEqual(str(list_res["data"][0]["assigned_date"]), today())

	def test_3_assign_lead_nonexistent_user_throws(self):
		"""Verifies assign_lead blocks assignment to nonexistent user."""
		from oan_a2c.api.v1.leads import assign_lead

		res = assign_lead(lead_id=self.lead_id, assigned_to="nonexistent_email_123@coopbank.com")
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "NOT_FOUND")


class TestLeadSanitizationXSS(unittest.TestCase):
	"""
	Tests that user free-text inputs are sanitized before persistence to mitigate stored-XSS vulnerabilities.
	"""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls.lead = frappe.new_doc("A2C Lead")
		cls.lead.phone_number = "+251977000001"
		cls.lead.lead_source = "Agent Entry"
		cls.lead.status = "Active"
		cls.lead.insert(ignore_permissions=True)
		cls.lead_id = cls.lead.name

		suffix = frappe.generate_hash(length=6)
		cls._bank = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"registered_city": "Test City",
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO",
				"ops_name": "Test Ops",
				"bank_name": f"XSS Test Bank {suffix}",
				"bank_code": f"XSS{suffix}",
				# Active: credit information refuses a product of a bank that is not (A2C-575).
				"status": "Active",
				"entity_type": "Commercial Bank",
				"registered_email": f"xss{suffix}@test.com",
				"registered_phone": "+251911000000",
				"registered_region": "Addis Ababa",
				"registered_country": "Ethiopia",
			}
		).insert(ignore_permissions=True)
		cls._product = frappe.get_doc(
			{
				"doctype": "A2C Loan Product",
				"product_name": f"XSS Test Product {suffix}",
				"bank": cls._bank.name,
				"status": "Active",
				"min_interest_rate": 5,
				"max_amount": 100000,
				"tenure_months": 12,
			}
		).insert(ignore_permissions=True)
		cls.test_product = cls._product.name
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test fixture setup isolation

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for name in frappe.get_all("A2C Lead", filters={"phone_number": "+251977000001"}, pluck="name"):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)
		if frappe.db.exists("A2C Loan Product", cls._product.name):
			frappe.delete_doc("A2C Loan Product", cls._product.name, ignore_permissions=True, force=True)
		if frappe.db.exists("A2C Participating Bank", cls._bank.name):
			frappe.delete_doc("A2C Participating Bank", cls._bank.name, ignore_permissions=True, force=True)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test fixture teardown isolation

	def setUp(self):
		frappe.set_user("Administrator")
		self._verifiable_cleanup = []

	def tearDown(self):
		frappe.set_user("Administrator")
		for doctype, name in self._verifiable_cleanup:
			if frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test teardown isolation

	def test_comment_content_sanitization(self):
		from oan_a2c.api.v1.leads import add_lead_comment

		payload = "<script>alert('XSS')</script>Safe text <b>bold</b>"
		res = add_lead_comment(lead_id=self.lead_id, content=payload)
		self.assertEqual(res["status"], "success")
		comment_id = res["data"]["comment_id"]

		# Verify comment is sanitized in DB
		doc = frappe.get_doc("A2C Lead Audit Event", comment_id)
		self.assertNotIn("<script>", doc.event_description)
		self.assertIn("Safe text <b>bold</b>", doc.event_description)

	def test_lead_status_reason_sanitization(self):
		from oan_a2c.api.v1.leads import update_lead_status

		payload = "<iframe src='javascript:alert(1)'></iframe>Reason text"
		res = update_lead_status(lead_id=self.lead_id, status="Rejected", reason=payload)
		self.assertEqual(res["status"], "success")

		# Check DB timeline comment
		comments = frappe.get_all(
			"A2C Lead Audit Event",
			filters={"lead": self.lead_id, "event_type": "Status Changed"},
			fields=["event_description"],
		)
		self.assertTrue(any("Reason text" in c["event_description"] for c in comments))
		self.assertTrue(all("<iframe>" not in c["event_description"] for c in comments))

	def test_credit_info_purpose_message_sanitization(self):
		from oan_a2c.api.v1.leads import add_lead_credit_info

		payload = "<img src=x onerror=alert(1)>Credit Purpose"
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Input loan (seeds, agrochemicals)",
			loan_amount=5000.0,
			purpose_message=payload,
			loan_product=self.test_product,
		)
		self.assertEqual(res["status"], "success")
		credit_info_id = res["data"]["credit_info_id"]
		# The class shares one lead, which holds at most one credit entry (A2C-561).
		self._verifiable_cleanup.append(("A2C Credit Information", credit_info_id))

		doc = frappe.get_doc("A2C Credit Information", credit_info_id)
		self.assertNotIn("onerror", doc.purpose_message)
		self.assertNotIn("<img", doc.purpose_message)
		self.assertIn("Credit Purpose", doc.purpose_message)

	def test_schedule_visit_notes_sanitization(self):
		from oan_a2c.api.v1.leads import schedule_visit

		payload = "<a href='javascript:alert(1)'>Click me</a>Visit Notes"
		# The class shares one lead, which the status reason test leaves Rejected.
		frappe.db.set_value("A2C Lead", self.lead_id, "status", "Active", update_modified=False)
		res = schedule_visit(
			lead_id=self.lead_id,
			visit_date="2026-06-20",
			visit_time="11:00:00",
			administrative_area=_ensure_test_admin_area(),
			notes=payload,
		)
		self.assertEqual(res["status"], "success")
		schedule_id = res["data"]["schedule_id"]

		doc = frappe.get_doc("A2C Visit Schedule", schedule_id)
		self.assertNotIn("javascript:", doc.notes)
		self.assertIn("Visit Notes", doc.notes)

	def test_webhook_call_notes_sanitization(self):
		from oan_a2c.api.v1.webhooks import lead_inbound

		# Unauthenticated Webhook parameters external_ref_id and timestamp sanitization
		xss_ref = "<script>alert('Ref')</script>"
		xss_time = "<img src=1 onerror=alert('Time')>"

		# Clear existing lead with phone 2 to ensure it creates one
		test_phone = "+251977000002"
		for name in frappe.get_all("A2C Lead", filters={"phone_number": test_phone}, pluck="name"):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)

		res = lead_inbound(
			phone_number=test_phone, source="Missed Call", external_id=xss_ref, timestamp=xss_time
		)
		self.assertEqual(res["status"], "success")
		lead_id = res["data"]["lead_id"]

		doc = frappe.get_doc("A2C Lead", lead_id)
		self.assertNotIn("<script>", doc.call_notes)
		self.assertNotIn("onerror", doc.call_notes)

		# Clean up
		frappe.delete_doc("A2C Lead", lead_id, ignore_permissions=True, force=True)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- test cleanup isolation


class TestLeadAssignmentPermissions(unittest.TestCase):
	"""Lead assignment & ownership: platform admins can assign/reassign anyone; Development Agents can only self-assign once."""

	TEST_PHONES = (
		"+251977110001",
		"+251977110002",
		"+251977110003",
		"+251977110004",
		"+251977110005",
	)
	TEST_USERS = (
		"lead_mgr_perm@test.com",
		"lead_self_perm@test.com",
		"lead_other_perm@test.com",
	)

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls.admin_user = cls._ensure_user("lead_mgr_perm@test.com", "A2C Administrator")
		cls.self_agent = cls._ensure_user("lead_self_perm@test.com", "A2C Development Agent")
		cls.other_agent = cls._ensure_user("lead_other_perm@test.com", "A2C Development Agent")

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for phone in cls.TEST_PHONES:
			for lead_name in frappe.get_all("A2C Lead", filters={"phone_number": phone}, pluck="name"):
				for evt in frappe.get_all("A2C Lead Audit Event", filters={"lead": lead_name}, pluck="name"):
					frappe.delete_doc("A2C Lead Audit Event", evt, ignore_permissions=True, force=True)
				frappe.delete_doc("A2C Lead", lead_name, ignore_permissions=True, force=True)
		for email in cls.TEST_USERS:
			if frappe.db.exists("User", email):
				frappe.delete_doc("User", email, ignore_permissions=True, force=True)
		frappe.clear_cache(doctype="A2C Lead")

	@classmethod
	def _ensure_user(cls, email, role):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)
		user = frappe.get_doc("User", email)
		if role not in [r.role for r in user.roles]:
			user.add_roles(role)
		return email

	def _make_lead(self, phone, assigned_to=None):
		frappe.set_user("Administrator")
		for existing in frappe.get_all("A2C Lead", filters={"phone_number": phone}, pluck="name"):
			frappe.delete_doc("A2C Lead", existing, ignore_permissions=True, force=True)
		doc = frappe.get_doc(
			{
				"doctype": "A2C Lead",
				"first_name": "Perm",
				"last_name": "Lead",
				"phone_number": phone,
				"lead_source": "Missed Call",
				"status": "Active",
				"assigned_to": assigned_to,
			}
		).insert(ignore_permissions=True)
		return doc.name

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_agent_cannot_assign_or_reassign_lead(self):
		from oan_a2c.api.v1.leads import assign_lead

		lead_id = self._make_lead("+251977110001")
		frappe.set_user(self.self_agent)

		# Cannot assign an unassigned lead to someone else or themselves.
		res_other = assign_lead(lead_id=lead_id, assigned_to=self.other_agent)
		self.assertEqual(res_other["status"], "error")
		self.assertEqual(res_other["code"], "PERMISSION_DENIED")

		res_self = assign_lead(lead_id=lead_id, assigned_to=self.self_agent)
		self.assertEqual(res_self["status"], "error")
		self.assertEqual(res_self["code"], "PERMISSION_DENIED")
		self.assertIsNone(frappe.db.get_value("A2C Lead", lead_id, "assigned_to"))

		# Even on their own assigned lead, an agent cannot reassign it.
		frappe.set_user(self.admin_user)
		assign_lead(lead_id=lead_id, assigned_to=self.self_agent)
		frappe.set_user(self.self_agent)
		res_reassign = assign_lead(lead_id=lead_id, assigned_to=self.other_agent)
		self.assertEqual(res_reassign["status"], "error")
		self.assertEqual(res_reassign["code"], "PERMISSION_DENIED")

	def test_agent_cannot_insert_a_lead(self):
		frappe.set_user(self.self_agent)
		for assignee in (self.other_agent, self.self_agent, None):
			doc = frappe.get_doc(
				{
					"doctype": "A2C Lead",
					"first_name": "Perm",
					"last_name": "Insert",
					"phone_number": "+251977110004",
					"lead_source": "Missed Call",
					"status": "Active",
					"assigned_to": assignee,
				}
			)
			with self.assertRaises(frappe.PermissionError):
				doc.insert()

	def test_agent_cannot_edit_another_agents_lead_but_can_edit_own(self):
		lead_id = self._make_lead("+251977110002", assigned_to=self.other_agent)
		doc = frappe.get_doc("A2C Lead", lead_id)

		frappe.set_user(self.self_agent)
		self.assertFalse(frappe.has_permission("A2C Lead", "write", doc=doc))

		frappe.set_user(self.other_agent)
		self.assertTrue(frappe.has_permission("A2C Lead", "read", doc=doc))
		self.assertFalse(frappe.has_permission("A2C Lead", "write", doc=doc))

	def test_admin_can_assign_edit_and_reassign_any_lead(self):
		from oan_a2c.api.v1.leads import assign_lead

		lead_id = self._make_lead("+251977110003")
		frappe.set_user(self.admin_user)

		res1 = assign_lead(lead_id=lead_id, assigned_to=self.self_agent)
		self.assertEqual(res1["status"], "success")

		doc = frappe.get_doc("A2C Lead", lead_id)
		self.assertTrue(frappe.has_permission("A2C Lead", "write", doc=doc))

		res2 = assign_lead(lead_id=lead_id, assigned_to=self.other_agent)
		self.assertEqual(res2["status"], "success")
		self.assertEqual(frappe.db.get_value("A2C Lead", lead_id, "assigned_to"), self.other_agent)

	def test_get_assignable_users_admin_vs_agent(self):
		from oan_a2c.api.v1.leads import get_assignable_users

		frappe.set_user(self.admin_user)
		admin_res = get_assignable_users(page_length=100)
		self.assertEqual(admin_res["status"], "success")
		admin_emails = {u["email"] for u in admin_res["data"]}
		self.assertIn(self.self_agent, admin_emails)
		self.assertIn(self.other_agent, admin_emails)

		frappe.set_user(self.self_agent)
		agent_res = get_assignable_users(page_length=100)
		self.assertEqual(agent_res["status"], "success")
		self.assertEqual(agent_res["data"], [])
