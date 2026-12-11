import ast
import importlib
import os
import unittest

from oan_auth_service.api import router as auth_router

from oan_a2c.api.router import _ROUTE_MODULES


class TestApiDecoratorEnforcement(unittest.TestCase):
	"""Enforces decorator conventions across the A2C API surface.

	Mandates:
	1. Zero endpoints in oan_a2c/api use the legacy @frappe.whitelist decorator,
	   as all routing is handled by oan_auth_service's REST router.
	2. Every registered route must be wrapped with the `@handle_api_errors` decorator
	   for consistent error formatting and request ID tracking.
	"""

	def test_no_whitelist_decorators_in_api(self):
		"""Assert that no functions in oan_a2c/api use @frappe.whitelist."""
		api_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "api"))
		whitelisted_functions = []

		for root, _, files in os.walk(api_dir):
			for file in files:
				if not file.endswith(".py"):
					continue

				filepath = os.path.join(root, file)
				with open(filepath) as f:
					try:
						tree = ast.parse(f.read(), filename=filepath)
					except SyntaxError:
						continue

				for node in ast.walk(tree):
					if isinstance(node, ast.FunctionDef):
						decorators = []
						for dec in node.decorator_list:
							if isinstance(dec, ast.Name):
								decorators.append(dec.id)
							elif isinstance(dec, ast.Call):
								if isinstance(dec.func, ast.Name):
									decorators.append(dec.func.id)
								elif isinstance(dec.func, ast.Attribute):
									decorators.append(dec.func.attr)
							elif isinstance(dec, ast.Attribute):
								decorators.append(dec.attr)

						if any("whitelist" in d for d in decorators):
							rel_path = os.path.relpath(filepath, api_dir)
							whitelisted_functions.append(f"{rel_path}:{node.lineno} def {node.name}")

		if whitelisted_functions:
			self.fail(
				"Found legacy `@frappe.whitelist` decorator on API functions. "
				"All endpoints must use REST routing without @frappe.whitelist:\n"
				+ "\n".join(whitelisted_functions)
			)

	def test_all_routes_have_handle_api_errors(self):
		"""Assert that every route this app registers has the @handle_api_errors decorator."""
		for module in _ROUTE_MODULES:
			importlib.import_module(module)

		handlers = sorted(
			{
				f"{handler.__module__}.{handler.__name__}"
				for rule in auth_router._rules
				if (handler := getattr(rule.endpoint, "__wrapped__", None))
				and handler.__module__.startswith("oan_a2c.")
			}
		)
		base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

		missing_decorator = []

		for handler in handlers:
			parts = handler.split(".")
			fn_name = parts[-1]
			rel_module_path = os.path.join(*parts[:-1]) + ".py"
			abs_file = os.path.join(base_dir, rel_module_path)

			if not os.path.exists(abs_file):
				missing_decorator.append(f"{handler}: file not found at {abs_file}")
				continue

			with open(abs_file) as f:
				try:
					tree = ast.parse(f.read(), filename=abs_file)
				except SyntaxError as e:
					missing_decorator.append(f"{handler}: syntax error in {abs_file}: {e}")
					continue

			found = False
			has_handle_errors = False
			for node in ast.walk(tree):
				if isinstance(node, ast.FunctionDef) and node.name == fn_name:
					found = True
					decorators = []
					for dec in node.decorator_list:
						if isinstance(dec, ast.Name):
							decorators.append(dec.id)
						elif isinstance(dec, ast.Call):
							if isinstance(dec.func, ast.Name):
								decorators.append(dec.func.id)
							elif isinstance(dec.func, ast.Attribute):
								decorators.append(dec.func.attr)
						elif isinstance(dec, ast.Attribute):
							decorators.append(dec.attr)

					if "handle_api_errors" in decorators:
						has_handle_errors = True
					break

			if not found:
				missing_decorator.append(f"{handler}: function definition not found in {abs_file}")
			elif not has_handle_errors:
				missing_decorator.append(f"{handler}: missing `@handle_api_errors` decorator")

		if missing_decorator:
			self.fail(
				"The following registered API endpoints are missing `@handle_api_errors`:\n"
				+ "\n".join(missing_decorator)
			)

	def test_route_serves_the_fully_decorated_function(self):
		"""`@route` registers the function directly below it, so it must sit above every other decorator.

		Anything stacked above `@route` is skipped on real HTTP calls (permission, bank scope and
		request validation checks included). The registered function has to be the module attribute,
		i.e. the outermost decorated callable.
		"""
		for module in _ROUTE_MODULES:
			importlib.import_module(module)

		misplaced = []
		for rule in auth_router._rules:
			registered = getattr(rule.endpoint, "__wrapped__", None)
			if registered is None or not registered.__module__.startswith("oan_a2c."):
				continue
			served = getattr(importlib.import_module(registered.__module__), registered.__name__, None)
			if served is not registered:
				misplaced.append(f"{rule.rule} -> {registered.__module__}.{registered.__name__}")

		self.assertFalse(
			misplaced,
			"Decorators sit above @route on these endpoints, so they never run:\n" + "\n".join(misplaced),
		)
