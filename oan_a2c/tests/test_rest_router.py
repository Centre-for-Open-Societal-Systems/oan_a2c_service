import json
import unittest

import frappe
import frappe.api
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from oan_a2c.api.router import dispatch_rest_request, ensure_routes_registered, get_routes_spec
from oan_a2c.tests.request_context import RequestContextMixin, sign_access_token


class TestRestRouter(RequestContextMixin, unittest.TestCase):
	"""Test suite for the A2C REST API Router and Werkzeug URL Map."""

	@classmethod
	def setUpClass(cls):
		cls.test_email = "test_rest_agent@coopbank.com"
		cls.test_password = "TestRestPassword@123"

		if not frappe.db.exists("User", cls.test_email):
			user = frappe.new_doc("User")
			user.email = cls.test_email
			user.first_name = "Test REST Agent"
			user.insert(ignore_permissions=True)

		from frappe.utils.password import update_password

		update_password(user=cls.test_email, pwd=cls.test_password)

		if not frappe.conf.get("encryption_key"):
			frappe.conf.encryption_key = "ci_cd_test_encryption_key_for_jwt"

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def test_all_routes_loaded(self):
		"""Verify the routes from openapi_v1.yaml and @route decorators are compiled in the URL Map."""
		ensure_routes_registered()
		routes = get_routes_spec()
		self.assertTrue(routes, "No routes found in spec")
		self.assertTrue(frappe.api.API_URL_MAP._rules, "No rules registered in API_URL_MAP")

	def test_public_auth_login_route_dispatch(self):
		"""Test routing POST /v1/auth/login to oan_auth_service's login handler."""
		frappe.cache.delete_keys("oan_auth:")
		frappe.cache.delete_keys("rl:")
		builder = EnvironBuilder(
			path="/v1/auth/login",
			method="POST",
			data=json.dumps({"usr": self.test_email, "pwd": self.test_password}),
			content_type="application/json",
		)
		req = Request(builder.get_environ())
		frappe.local.request = req

		response = dispatch_rest_request(req)
		self.assertEqual(response.status_code, 200)
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(body.get("status"), "success")
		self.assertIn("access_token", body.get("data", {}))

	def test_404_not_found_response(self):
		"""Test that non-existent routes return standard 404 error envelope."""
		builder = EnvironBuilder(path="/v1/non/existent/endpoint", method="GET")
		req = Request(builder.get_environ())
		frappe.local.request = req

		response = dispatch_rest_request(req)
		self.assertEqual(response.status_code, 404)
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(body.get("status"), "error")
		self.assertEqual(body.get("code"), "NOT_FOUND")

	def test_405_method_not_allowed(self):
		"""Test that invalid HTTP verbs return standard 405 error envelope."""
		# /v1/auth/login only accepts POST
		builder = EnvironBuilder(path="/v1/auth/login", method="DELETE")
		req = Request(builder.get_environ())
		frappe.local.request = req

		response = dispatch_rest_request(req)
		self.assertEqual(response.status_code, 405)
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(body.get("status"), "error")
		self.assertEqual(body.get("code"), "METHOD_NOT_ALLOWED")

	def test_authenticated_route_with_jwt(self):
		"""Dispatch an authenticated a2c route, GET /v1/me/profile, with a valid Bearer JWT."""
		token = sign_access_token(self.test_email)
		builder = EnvironBuilder(
			path="/v1/me/profile",
			method="GET",
			headers={"Authorization": f"Bearer {token}"},
		)
		req = Request(builder.get_environ())
		frappe.local.request = req
		self._mock_headers["Authorization"] = f"Bearer {token}"

		from oan_auth_service.api.middleware import validate_jwt_request

		validate_jwt_request(req)

		response = dispatch_rest_request(req)
		self.assertEqual(response.status_code, 200)
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(body.get("status"), "success")

	def test_route_with_path_parameter_resolution(self):
		"""Test route matching and parameter extraction for complex path variables."""
		ensure_routes_registered()
		adapter = frappe.api.API_URL_MAP.bind("localhost", "/")
		endpoint, path_args = adapter.match("/api/v1/catalog/banks/BANK-001", method="GET")
		self.assertTrue(callable(endpoint))
		self.assertEqual(path_args.get("bank"), "BANK-001")

		# Test multi-param path: /api/v1/loan-applications/<application_id>/documents/<file_id>/content
		endpoint2, path_args2 = adapter.match(
			"/api/v1/loan-applications/APP-123/documents/DOC-456/content", method="GET"
		)
		self.assertTrue(callable(endpoint2))
		self.assertEqual(path_args2.get("application_id"), "APP-123")
		self.assertEqual(path_args2.get("file_id"), "DOC-456")

	def test_catalog_browse_with_query_params(self):
		"""Test query parameter extraction for GET /api/v1/catalog/products."""
		ensure_routes_registered()
		adapter = frappe.api.API_URL_MAP.bind("localhost", "/")
		endpoint, _path_args = adapter.match("/api/v1/catalog/products", method="GET")
		self.assertTrue(callable(endpoint))

	def test_basic_profile_routes_matching(self):
		"""Test route matching for both with-id and without-id basic-profile routes."""
		ensure_routes_registered()
		adapter = frappe.api.API_URL_MAP.bind("localhost", "/")

		# Without ID (farmer self-service / authenticated caller)
		endpoint_no_id, path_args_no_id = adapter.match(
			"/api/v1/loan-applications/basic-profile", method="GET"
		)
		self.assertTrue(callable(endpoint_no_id))
		self.assertEqual(path_args_no_id, {})

		# With ID (agent / staff caller)
		endpoint_with_id, path_args_with_id = adapter.match(
			"/api/v1/loan-applications/LEAD-001/basic-profile", method="GET"
		)
		self.assertTrue(callable(endpoint_with_id))
		self.assertEqual(path_args_with_id.get("lead_id"), "LEAD-001")
