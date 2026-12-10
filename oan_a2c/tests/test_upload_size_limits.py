"""A2C-564: upload limits are checked on the decoded file and refused in plain words.

The KYC document limit is 10 MB of PDF (the number the KYC & Compliance page shows),
not 15,000,000 characters of Base64, which let files up to about 11.25 MB through
and refused larger ones with "String should have at most 15000000 characters".
"""

import base64
import unittest

import frappe

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE
from oan_a2c.api.v1.seller.onboarding import (
	IMAGE_MAX_FILE_SIZE,
	KYC_MAX_FILE_SIZE,
	base64_length,
	upload_image,
	upload_kyc_document,
)
from oan_a2c.tests.test_users_api import _create_test_bank, _create_test_user

MB = 1024 * 1024
KYC_TOO_LARGE = "The file is too large. Please upload a PDF smaller than 10 MB."
IMAGE_TOO_LARGE = "File size exceeds 5MB limit."


def _pdf_bytes(padding: int) -> bytes:
	"""A one-page PDF that pypdf can read (Frappe parses PDFs on File insert), made
	bigger by a comment line of `padding` bytes after the header."""
	objects = (
		b"<< /Type /Catalog /Pages 2 0 R >>",
		b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
		b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
	)
	out = b"%PDF-1.4\n%" + b"0" * padding + b"\n"
	offsets = []
	for number, body in enumerate(objects, start=1):
		offsets.append(len(out))
		out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
	xref = len(out)
	out += b"xref\n0 4\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
	out += b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
	return out


def _pdf(size: int) -> str:
	"""Base64 of a valid PDF of exactly `size` bytes."""
	padding = size - len(_pdf_bytes(0))
	data = _pdf_bytes(padding)
	# The startxref offset gains digits as the padding grows; correct for them.
	data = _pdf_bytes(padding - (len(data) - size))
	assert len(data) == size, (len(data), size)
	return base64.b64encode(data).decode()


def _png(size: int) -> str:
	header = b"\x89PNG\r\n\x1a\n"
	return base64.b64encode(header + b"0" * (size - len(header))).decode()


class TestBase64Length(unittest.TestCase):
	def test_matches_the_encoder(self):
		for size in (0, 1, 2, 3, 4, KYC_MAX_FILE_SIZE - 1, KYC_MAX_FILE_SIZE, KYC_MAX_FILE_SIZE + 1):
			with self.subTest(size=size):
				self.assertEqual(base64_length(size), len(base64.b64encode(b"0" * size)))

	def test_limit_is_ten_megabytes_of_file(self):
		self.assertEqual(KYC_MAX_FILE_SIZE, 10 * MB)


class TestKycUploadSizeLimit(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		suffix = frappe.generate_hash(length=6)
		cls.bank = _create_test_bank(f"A2C564_{suffix}", "A2C-564 Bank")
		cls.bank_admin = _create_test_user(
			f"a2c564_admin_{suffix}@oan.test", "Bank Admin", BANK_ADMIN_ROLE, cls.bank
		)
		# Commit so the fixtures survive the rollback handle_api_errors runs on each refused request.
		frappe.db.commit()  # nosemgrep

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for perm in frappe.get_all("User Permission", filters={"user": cls.bank_admin}, pluck="name"):
			frappe.delete_doc("User Permission", perm, force=True, ignore_permissions=True)
		frappe.delete_doc("User", cls.bank_admin, force=True, ignore_permissions=True)
		frappe.delete_doc("A2C Participating Bank", cls.bank, force=True, ignore_permissions=True)
		# Commit the clean-up of the fixtures committed in setUpClass.
		frappe.db.commit()  # nosemgrep

	def setUp(self):
		frappe.local.response = frappe._dict()
		# Creating the fixtures logs an outgoing-email notice that would otherwise be
		# prefixed to the first error message.
		frappe.local.message_log = []
		frappe.set_user(self.bank_admin)

	def tearDown(self):
		frappe.set_user("Administrator")
		# Deleting the File removes the stored PDF from disk too.
		for name in self._kyc_files():
			frappe.delete_doc("File", name, force=True, ignore_permissions=True)
		frappe.db.commit()  # nosemgrep

	def _kyc_files(self) -> list[str]:
		return frappe.get_all(
			"File",
			filters={"attached_to_doctype": "A2C Participating Bank", "attached_to_name": self.bank},
			pluck="name",
		)

	def _assert_too_large(self, res):
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res["status"], "error", res)
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertEqual(res["message"], KYC_TOO_LARGE)
		self.assertFalse(res.get("details"))
		self.assertEqual(self._kyc_files(), [])

	def test_file_of_exactly_ten_megabytes_is_accepted(self):
		res = upload_kyc_document(filename="tax-certificate.pdf", filedata=_pdf(KYC_MAX_FILE_SIZE))

		self.assertEqual(res["status"], "success", res)
		file_url = res["data"]["file_url"]
		self.assertEqual(frappe.db.get_value("A2C Participating Bank", self.bank, "kyc_document"), file_url)
		self.assertEqual(frappe.db.get_value("File", {"file_url": file_url}, "file_size"), KYC_MAX_FILE_SIZE)

	def test_file_one_byte_over_the_limit_is_refused(self):
		# Same Base64 length as exactly 10 MB, so the decoded-size check is what refuses it.
		filedata = _pdf(KYC_MAX_FILE_SIZE + 1)
		self.assertEqual(len(filedata), base64_length(KYC_MAX_FILE_SIZE))

		self._assert_too_large(upload_kyc_document(filename="tax-certificate.pdf", filedata=filedata))

	def test_file_between_ten_and_eleven_megabytes_is_refused(self):
		# Under the old 15,000,000-character cap: this one used to be stored.
		filedata = _pdf(int(10.5 * MB))
		self.assertLess(len(filedata), 15_000_000)

		self._assert_too_large(upload_kyc_document(filename="tax-certificate.pdf", filedata=filedata))

	def test_fourteen_megabyte_file_gets_the_plain_message(self):
		# The file from the ticket: refused before, but as "String should have at most 15000000 characters".
		self._assert_too_large(upload_kyc_document(filename="tax-certificate.pdf", filedata=_pdf(14 * MB)))

	def test_oversized_text_that_is_not_base64_is_refused_as_too_large(self):
		# The length guard runs before decoding, so nothing this big is decoded.
		filedata = "!" * (base64_length(KYC_MAX_FILE_SIZE) + 1)

		self._assert_too_large(upload_kyc_document(filename="tax-certificate.pdf", filedata=filedata))


class TestImageUploadSizeLimit(unittest.TestCase):
	def setUp(self):
		frappe.local.response = frappe._dict()
		frappe.set_user("Administrator")

	def _assert_too_large(self, res):
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertEqual(res["details"], {"filedata": IMAGE_TOO_LARGE})

	def test_image_one_byte_over_five_megabytes_is_refused(self):
		self._assert_too_large(upload_image(filename="logo.png", filedata=_png(IMAGE_MAX_FILE_SIZE + 1)))

	def test_six_megabyte_image_gets_the_plain_message(self):
		# Over the old 7,000,000-character cap, which answered with a character count.
		self._assert_too_large(upload_image(filename="logo.png", filedata=_png(6 * MB)))
