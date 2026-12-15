import unittest

import frappe

from oan_a2c.api.v1.seller.loan_products import create_product, set_product_status, update_product


class TestLoanProductOnboarding(unittest.TestCase):
	"""Integration coverage for FR-AGL-CP-03 (create_product).

	create_product had schema-level coverage only (test_pydantic_validation.py) --
	nothing exercised the actual API: which bank a product lands under, the Bank
	Admin auto-approval hook on A2CLoanProduct.before_save, the inactive-bank
	guard, and bulk creation. This file closes that gap.
	"""

	@classmethod
	def setUpClass(cls):
		cls.active_bank = cls._ensure_bank("ONBOARD_ACTIVE", "Onboarding Active Bank", "Active")
		cls.inactive_bank = cls._ensure_bank("ONBOARD_INREVIEW", "Onboarding In Review Bank", "In Review")

		cls.agent_email = "onboarding_agent@test.com"
		cls._ensure_user(cls.agent_email, "A2C Bank Agent", cls.active_bank)

		cls.admin_email = "onboarding_admin@test.com"
		cls._ensure_user(cls.admin_email, "A2C Bank Admin", cls.active_bank)

		cls.inactive_agent_email = "onboarding_inactive_agent@test.com"
		cls._ensure_user(cls.inactive_agent_email, "A2C Bank Agent", cls.inactive_bank)

		cls.category = cls._ensure_term("A2C Term Category", "onboarding-loan-type", "Onboarding Loan Type")
		cls.tag = cls._ensure_term("A2C Term Tag", "onboarding-tag", "Onboarding Tag")

	@staticmethod
	def _ensure_term(doctype, term_id, term_name):
		if not frappe.db.exists("A2C Term", term_id):
			frappe.get_doc(
				{"doctype": "A2C Term", "term_id": term_id, "term_name": term_name, "slug": term_id}
			).insert(ignore_permissions=True, ignore_mandatory=True)
		if not frappe.db.exists(doctype, term_id):
			frappe.get_doc({"doctype": doctype, "term": term_id}).insert(
				ignore_permissions=True, ignore_mandatory=True
			)
		return term_id

	@staticmethod
	def _ensure_bank(bank_code, bank_name, status):
		existing = frappe.db.exists("A2C Participating Bank", {"bank_code": bank_code})
		if existing:
			return existing
		doc = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"bank_code": bank_code,
				"bank_name": bank_name,
				"entity_type": "Commercial Bank",
				"registered_region": "Addis Ababa",
				"registered_country": "Ethiopia",
				"registered_email": f"{bank_code.lower()}@test.com",
				"registered_phone": "+251900000001",
				"status": status,
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO",
				"ops_name": "Test Ops",
			}
		).insert(ignore_permissions=True)
		return doc.name

	@staticmethod
	def _ensure_user(email, role, bank):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"roles": [{"role": role}],
				}
			).insert(ignore_permissions=True, ignore_mandatory=True)
		if not frappe.db.exists(
			"User Permission", {"user": email, "allow": "A2C Participating Bank", "for_value": bank}
		):
			frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": email,
					"allow": "A2C Participating Bank",
					"for_value": bank,
				}
			).insert(ignore_permissions=True)

	def tearDown(self):
		frappe.set_user("Administrator")

	@staticmethod
	def _login(email):
		"""Switch session user, clearing the permission/user-permission cache too.

		frappe.set_user alone leaves has_permission's per-user cache in place;
		within one test-runner process that lets a bank resolved for a previous
		test's user bleed into this one (see test_bank_scope_enforcement's fix
		for the same class of leak). Always route user switches through here.
		"""
		frappe.set_user(email)
		frappe.clear_cache(user=email)

	@classmethod
	def _payload(cls, **overrides):
		payload = {
			"product_name": f"Onboarding Test Product {frappe.generate_hash(length=6)}",
			"min_interest_rate": 5,
			"max_interest_rate": 12,
			"min_amount": 1000,
			"max_amount": 50000,
			"tenure_months": 6,
			"categories": [cls.category],
		}
		payload.update(overrides)
		return payload

	@staticmethod
	def _terms(product_id, term_type):
		field = "term_category" if term_type == "Category" else "term_tag"
		return frappe.get_all(  # bank-scope-exempt: test reads back its own product
			"A2C Term Relationship",
			filters={"loan_product": product_id, "term_type": term_type},
			pluck=field,
		)

	def _product_count(self):
		return frappe.db.count("A2C Loan Product", {"bank": self.active_bank})

	def test_bank_agent_created_product_starts_pending_approval(self):
		self._login(self.agent_email)
		res = create_product(**self._payload())
		self.assertEqual(res.get("status"), "success", str(res))

		product_id = res["data"]["product_ids"][0]
		status = frappe.db.get_value("A2C Loan Product", product_id, "status")
		self.assertEqual(status, "Pending Approval")

	def test_bank_admin_created_product_is_auto_approved(self):
		"""Aruna's auto-approval request: a Bank Admin's own product skips review."""
		self._login(self.admin_email)
		res = create_product(**self._payload())
		self.assertEqual(res.get("status"), "success", str(res))

		product_id = res["data"]["product_ids"][0]
		status = frappe.db.get_value("A2C Loan Product", product_id, "status")
		self.assertEqual(status, "Active", "a Bank Admin-created product should auto-approve on creation")

	def test_create_product_is_bound_to_the_callers_own_bank(self):
		"""bank_scoped resolves the bank from the session -- a client can't set it."""
		self._login(self.agent_email)
		res = create_product(**self._payload())
		product_id = res["data"]["product_ids"][0]
		bank = frappe.db.get_value("A2C Loan Product", product_id, "bank")
		self.assertEqual(bank, self.active_bank)

	def test_create_product_blocked_for_an_inactive_bank(self):
		self._login(self.inactive_agent_email)
		res = create_product(**self._payload())
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "PERMISSION_DENIED")

	def test_bulk_create_returns_one_id_per_product(self):
		self._login(self.agent_email)
		res = create_product(
			products=[
				self._payload(product_name=f"Bulk A {frappe.generate_hash(length=4)}"),
				self._payload(product_name=f"Bulk B {frappe.generate_hash(length=4)}"),
			]
		)
		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(len(res["data"]["product_ids"]), 2)

	def test_min_amount_greater_than_max_amount_is_rejected(self):
		self._login(self.agent_email)
		res = create_product(**self._payload(min_amount=50000, max_amount=1000))
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR")

	# --- A2C-570: Loan Type (category) is mandatory, tags are accepted on create ---

	def _assert_rejected(self, res, text):
		self.assertEqual(res.get("status"), "error", str(res))
		self.assertEqual(res.get("code"), "VALIDATION_ERROR", str(res))
		self.assertIn(text, str(res), str(res))

	def test_create_without_loan_type_is_rejected_and_creates_nothing(self):
		self._login(self.agent_email)
		payload = self._payload()
		del payload["categories"]
		before = self._product_count()

		res = create_product(**payload)

		self._assert_rejected(res, "Loan Type is required")
		self.assertEqual(self._product_count(), before)

	def test_create_with_empty_loan_type_is_rejected(self):
		self._login(self.agent_email)
		res = create_product(**self._payload(categories=[]))
		self._assert_rejected(res, "Loan Type is required")

	def test_create_with_unknown_loan_type_is_rejected_and_creates_nothing(self):
		self._login(self.agent_email)
		before = self._product_count()

		res = create_product(**self._payload(categories=["no-such-loan-type"]))

		self._assert_rejected(res, "Category 'no-such-loan-type' does not exist.")
		self.assertEqual(self._product_count(), before)

	def test_create_with_unknown_tag_is_rejected_and_creates_nothing(self):
		self._login(self.agent_email)
		before = self._product_count()

		res = create_product(**self._payload(tags=["no-such-tag"]))

		self._assert_rejected(res, "Tag 'no-such-tag' does not exist.")
		self.assertEqual(self._product_count(), before)

	def test_create_saves_loan_type_and_tags(self):
		self._login(self.agent_email)
		res = create_product(**self._payload(tags=[self.tag, self.tag]))
		self.assertEqual(res.get("status"), "success", str(res))

		product_id = res["data"]["product_ids"][0]
		self.assertEqual(self._terms(product_id, "Category"), [self.category])
		self.assertEqual(self._terms(product_id, "Tag"), [self.tag], "duplicate ids are linked once")

	def test_bulk_create_with_one_product_missing_loan_type_creates_nothing(self):
		self._login(self.agent_email)
		without_type = self._payload()
		del without_type["categories"]
		before = self._product_count()

		res = create_product(products=[self._payload(), without_type])

		self._assert_rejected(res, "Loan Type is required")
		self.assertIn("products.1", res.get("details") or {}, str(res))
		self.assertEqual(self._product_count(), before)

	def test_loan_type_cannot_be_cleared_on_edit(self):
		from oan_a2c.api.v1.seller.taxonomy import set_product_categories

		self._login(self.agent_email)
		product_id = create_product(**self._payload())["data"]["product_ids"][0]

		res = set_product_categories(product_id=product_id, term_ids=[])

		self._assert_rejected(res, "Loan Type is required")
		self.assertEqual(self._terms(product_id, "Category"), [self.category])

	# --- A2C-603: content edits never activate a product; Active and Archived are locked ---

	def _agent_product(self):
		self._login(self.agent_email)
		res = create_product(**self._payload())
		self.assertEqual(res.get("status"), "success", str(res))
		return res["data"]["product_ids"][0]

	def _product_with_status(self, status):
		product_id = self._agent_product()
		frappe.db.set_value("A2C Loan Product", product_id, "status", status)
		return product_id

	def test_bank_admin_edit_keeps_pending_approval_product_pending(self):
		from oan_a2c.api.v1.seller.loan_products import update_product

		product_id = self._agent_product()
		self._login(self.admin_email)

		res = update_product(product_id=product_id, max_amount=75000)

		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(res["data"]["status"], "Pending Approval")
		doc = frappe.get_doc("A2C Loan Product", product_id)
		self.assertEqual(doc.status, "Pending Approval")
		self.assertEqual(doc.max_amount, 75000)

	def test_bank_admin_edit_of_pending_product_is_audited_without_status_change(self):
		from oan_a2c.api.v1.seller.loan_products import update_product

		product_id = self._agent_product()
		self._login(self.admin_email)
		update_product(product_id=product_id, max_amount=75000)

		events = frappe.get_all(  # bank-scope-exempt: test reads back its own product
			"A2C Loan Product Audit Event",
			filters={"loan_product": product_id},
			fields=["event_type", "from_status", "to_status", "event_description"],
		)
		self.assertEqual(len(events), 1, str(events))
		self.assertEqual(events[0]["event_type"], "Product Updated")
		self.assertEqual(events[0]["from_status"], "Pending Approval")
		self.assertEqual(events[0]["to_status"], "Pending Approval")
		self.assertIn("max_amount", events[0]["event_description"])

	def test_pending_product_edited_by_bank_admin_can_then_be_approved(self):
		from oan_a2c.api.v1.seller.loan_products import set_product_status, update_product

		product_id = self._agent_product()
		self._login(self.admin_email)
		update_product(product_id=product_id, max_amount=75000)

		res = set_product_status(product_id=product_id, status="Active", reason="Reviewed")

		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(frappe.db.get_value("A2C Loan Product", product_id, "status"), "Active")
		self.assertTrue(
			frappe.db.exists(
				"A2C Loan Product Audit Event",
				{
					"loan_product": product_id,
					"from_status": "Pending Approval",
					"to_status": "Active",
					"reason": "Reviewed",
				},
			)
		)

	def test_bank_agent_edit_keeps_pending_approval_product_pending(self):
		from oan_a2c.api.v1.seller.loan_products import update_product

		product_id = self._agent_product()

		res = update_product(product_id=product_id, max_amount=75000)

		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(frappe.db.get_value("A2C Loan Product", product_id, "status"), "Pending Approval")

	def test_no_role_can_edit_an_active_or_archived_product(self):
		"""PR #216 review: a live (Active) product is not editable, for a Bank Admin either."""
		from oan_a2c.api.v1.seller.loan_products import update_product

		for status in ("Active", "Archived"):
			for email in (self.admin_email, self.agent_email):
				with self.subTest(status=status, user=email):
					product_id = self._product_with_status(status)
					self._login(email)

					res = update_product(product_id=product_id, max_amount=75000)

					self.assertEqual(res.get("status"), "error", str(res))
					doc = frappe.get_doc("A2C Loan Product", product_id)
					self.assertEqual(doc.status, status)
					self.assertEqual(doc.max_amount, 50000, "the edit must not be saved")

	def test_editing_a_rejected_product_resubmits_it_for_every_role(self):
		"""An edit never activates: a Bank Admin's edit of a Rejected product also goes back to review."""
		from oan_a2c.api.v1.seller.loan_products import update_product

		for email in (self.admin_email, self.agent_email):
			with self.subTest(user=email):
				product_id = self._product_with_status("Rejected")
				self._login(email)

				res = update_product(product_id=product_id, max_amount=75000)

				self.assertEqual(res.get("status"), "success", str(res))
				doc = frappe.get_doc("A2C Loan Product", product_id)
				self.assertEqual(doc.status, "Pending Approval")
				self.assertEqual(doc.max_amount, 75000)

	def test_status_only_changes_on_an_active_product_still_work(self):
		"""The edit lock covers content only: archiving a live product is not an edit."""
		from oan_a2c.api.v1.seller.loan_products import set_product_status

		product_id = self._product_with_status("Active")
		self._login(self.admin_email)

		res = set_product_status(product_id=product_id, status="Archived", reason="Discontinued")

		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(frappe.db.get_value("A2C Loan Product", product_id, "status"), "Archived")

	def test_each_missing_mandatory_field_is_named(self):
		self._login(self.agent_email)
		for field in ("product_name", "min_interest_rate", "max_amount", "tenure_months"):
			with self.subTest(field=field):
				payload = self._payload()
				del payload[field]
				res = create_product(**payload)
				self._assert_rejected(res, field)

	# --- A2C-604: a blank Max Interest Rate (stored as 0) is "not set" ---

	def _create(self, email, **overrides):
		self._login(email)
		res = create_product(**self._payload(**overrides))
		self.assertEqual(res.get("status"), "success", str(res))
		return res["data"]["product_ids"][0]

	def _without_max_rate(self, email=None):
		product_id = self._create(email or self.agent_email, max_interest_rate=None)
		# The Percent column keeps a blank as 0: that stored 0 is what used to fail.
		self.assertEqual(frappe.db.get_value("A2C Loan Product", product_id, "max_interest_rate"), 0)
		return product_id

	def _set_status(self, product_id, status):
		self._login(self.admin_email)
		res = set_product_status(product_id=product_id, status=status, reason="A2C-604 test")
		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(frappe.db.get_value("A2C Loan Product", product_id, "status"), status)

	def test_product_without_max_rate_can_be_archived(self):
		self._set_status(self._without_max_rate(self.admin_email), "Archived")

	def test_product_without_max_rate_can_be_approved(self):
		self._set_status(self._without_max_rate(), "Active")

	def test_product_without_max_rate_can_be_rejected(self):
		self._set_status(self._without_max_rate(), "Rejected")

	def test_product_without_max_rate_can_be_edited(self):
		product_id = self._without_max_rate()
		res = update_product(product_id=product_id, description="Changed by A2C-604 test")
		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(
			frappe.db.get_value("A2C Loan Product", product_id, "description"), "Changed by A2C-604 test"
		)

	def test_min_rate_above_max_rate_is_rejected_on_edit(self):
		product_id = self._create(self.agent_email)
		res = update_product(product_id=product_id, min_interest_rate=10, max_interest_rate=5)
		self._assert_rejected(res, "Minimum interest rate cannot be greater than maximum interest rate.")
		self.assertEqual(frappe.db.get_value("A2C Loan Product", product_id, "min_interest_rate"), 5)

	def test_min_rate_above_stored_max_rate_is_rejected_on_edit(self):
		# Only one end sent: the check uses the stored max (12).
		product_id = self._create(self.agent_email)
		res = update_product(product_id=product_id, min_interest_rate=15)
		self._assert_rejected(res, "Minimum interest rate cannot be greater than maximum interest rate.")

	def test_min_rate_above_max_rate_is_rejected_on_create(self):
		self._login(self.agent_email)
		before = self._product_count()
		res = create_product(**self._payload(min_interest_rate=10, max_interest_rate=5))
		self._assert_rejected(res, "Minimum interest rate cannot be greater than maximum interest rate.")
		# Field-keyed, like a schema error, so the UI can show it under the input.
		self.assertEqual(
			res["details"],
			{"min_interest_rate": "Minimum interest rate cannot be greater than maximum interest rate."},
		)
		self.assertEqual(self._product_count(), before)

	def test_explicit_zero_max_rate_is_not_set(self):
		product_id = self._create(self.agent_email, max_interest_rate=0)
		self._set_status(product_id, "Active")

	def test_bulk_create_with_one_bad_range_creates_nothing(self):
		self._login(self.agent_email)
		before = self._product_count()
		good = self._payload()
		bad = self._payload(min_interest_rate=10, max_interest_rate=5)
		res = create_product(products=[good, bad])
		self._assert_rejected(res, "Minimum interest rate cannot be greater than maximum interest rate.")
		self.assertEqual(self._product_count(), before, "the first product must be rolled back too")

	def test_desk_save_names_the_field_by_its_label(self):
		product_id = self._create(self.agent_email)
		frappe.set_user("Administrator")
		doc = frappe.get_doc("A2C Loan Product", product_id)
		doc.max_interest_rate = 25
		with self.assertRaises(frappe.ValidationError) as ctx:
			doc.save()
		self.assertIn("Maximum Interest Rate: Input should be less than or equal to 20", str(ctx.exception))

	def test_rename_keeps_the_slug(self):
		product_id = self._create(self.agent_email)
		slug = frappe.db.get_value("A2C Loan Product", product_id, "slug")
		res = update_product(product_id=product_id, product_name=f"Renamed {frappe.generate_hash(length=6)}")
		self.assertEqual(res.get("status"), "success", str(res))
		self.assertEqual(frappe.db.get_value("A2C Loan Product", product_id, "slug"), slug)

	def test_min_amount_above_max_amount_message_has_no_field_names(self):
		self._login(self.agent_email)
		res = create_product(**self._payload(min_amount=50000, max_amount=1000))
		self._assert_rejected(res, "Minimum loan amount cannot be greater than maximum loan amount.")

	def test_product_with_both_rates_can_be_archived(self):
		self._set_status(self._create(self.admin_email), "Archived")

	def test_status_change_does_not_recheck_untouched_details(self):
		# A stored value the rules would refuse (here min > max, saved before a rule
		# existed) does not block a status-only change.
		product_id = self._create(self.admin_email)
		frappe.db.set_value("A2C Loan Product", product_id, "min_interest_rate", 15)
		self._set_status(product_id, "Archived")

	def test_doctype_save_rejects_min_rate_above_max_rate(self):
		product_id = self._create(self.agent_email)
		frappe.set_user("Administrator")
		doc = frappe.get_doc("A2C Loan Product", product_id)
		doc.max_interest_rate = 3
		with self.assertRaises(frappe.ValidationError) as ctx:
			doc.save()
		self.assertIn(
			"Minimum interest rate cannot be greater than maximum interest rate.", str(ctx.exception)
		)
