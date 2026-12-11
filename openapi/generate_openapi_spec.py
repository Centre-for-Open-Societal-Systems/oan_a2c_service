#!/usr/bin/env python3
"""
generate_openapi_spec.py

Refreshes openapi_v1.yaml and openapi_v1.public.yaml from the code.

The committed openapi_v1.yaml is the base document (paths, response schemas, the
`x-legacy-rpc-method` and `x-schema-confidence` extensions). This script overlays what
the code now says -- @api_doc summaries and tags, @validate_request request models, the
registered routes' path parameter names and guest access -- and writes both files.

Request schemas are merged, not replaced: the Pydantic model adds what it can express
(properties, `required`, length and format limits) and the base schema keeps the
descriptions and limits its validators enforce but JSON Schema cannot show. Put a rule
the spec should show on the Pydantic field.

Run it as a script (`python openapi/generate_openapi_spec.py`) with the bench
environment active.
"""

import copy
import importlib
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from oan_auth_service.openapi_generator import api_doc_of, oas30

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
INTERNAL_SPEC_OUTPUT = SCRIPT_DIR / "openapi_v1.yaml"
PUBLIC_SPEC_OUTPUT = SCRIPT_DIR / "openapi_v1.public.yaml"

STRIP_KEYS = {"x-legacy-rpc-method", "x-schema-confidence"}


def strip_extensions(o: Any) -> Any:
	if isinstance(o, dict):
		return {k: strip_extensions(v) for k, v in o.items() if k not in STRIP_KEYS}
	if isinstance(o, list):
		return [strip_extensions(v) for v in o]
	return o


def _request_schema_of(fn: Any) -> Any:
	curr = fn
	while curr is not None:
		schema = getattr(curr, "_request_schema", None)
		if schema is not None:
			return schema
		curr = getattr(curr, "__wrapped__", None)
	return None


def _resolve_endpoint(dotted: str) -> Any:
	module_path, _, attr = dotted.rpartition(".")
	if not module_path or not attr:
		return None
	try:
		mod = importlib.import_module(module_path)
	except Exception as exc:
		print(f"Warning: skipping @api_doc overlay for {dotted}: {exc}", file=sys.stderr)
		return None
	return getattr(mod, attr, None)


HTTP_METHODS = {"get", "post", "put", "patch", "delete"}


def _path_shape(path: str) -> str:
	"""`/v1/leads/{id}` and `/v1/leads/<lead_id>` share one shape, whatever the param is called."""
	return re.sub(r"<[^>]+>|\{[^}]+\}", "{}", path)


def _registered_routes() -> dict[tuple[str, str], dict[str, Any]]:
	"""The routes the app really serves, keyed by (method, path shape)."""
	from oan_auth_service.api import router as auth_router

	from oan_a2c.api.router import _ROUTE_MODULES

	for module in _ROUTE_MODULES:
		importlib.import_module(module)

	routes: dict[tuple[str, str], dict[str, Any]] = {}
	for rule in auth_router._rules:
		path = rule.rule.removeprefix("/api")
		meta = getattr(rule.endpoint, "_route", {})
		for method in rule.methods - {"HEAD", "OPTIONS"}:
			routes[(method.lower(), _path_shape(path))] = {
				"path": path,
				"allow_guest": meta.get("allow_guest"),
			}
	return routes


_BEARER_ONLY = [{"BearerAuth": []}]


def _align_with_registered_routes(doc: dict[str, Any]) -> None:
	"""Name path params as the code does, and make each route's `security` follow its guest access."""
	routes = _registered_routes()
	aligned: dict[str, Any] = {}
	for path, item in (doc.get("paths") or {}).items():
		spec_params = re.findall(r"\{([^}]+)\}", path)
		renames: dict[str, str] = {}
		for method, op in item.items():
			route = routes.get((method, _path_shape(path))) if method in HTTP_METHODS else None
			if not route or not isinstance(op, dict):
				continue
			code_params = re.findall(r"<(?:[^:>]+:)?([^>]+)>", route["path"])
			renames = dict(zip(spec_params, code_params, strict=False))
			if route["allow_guest"] is False and op.get("security") == []:
				op.pop("security")
			elif route["allow_guest"] and op.get("security", _BEARER_ONLY) == _BEARER_ONLY:
				# Only a plain login requirement follows the route; a partner or dashboard key stays.
				op["security"] = []
		new_path = path
		for old, new in renames.items():
			new_path = new_path.replace("{" + old + "}", "{" + new + "}")
		for params in [item.get("parameters") or []] + [
			op.get("parameters") or [] for m, op in item.items() if m in HTTP_METHODS and isinstance(op, dict)
		]:
			for param in params:
				if isinstance(param, dict) and param.get("in") == "path":
					param["name"] = renames.get(param["name"], param["name"])
		aligned[new_path] = item
	doc["paths"] = aligned


# What a Pydantic constraint says that the base schema may not: kept only where the base is silent.
_LIMIT_KEYS = (
	"minLength",
	"maxLength",
	"minimum",
	"maximum",
	"pattern",
	"format",
	"enum",
	"minItems",
	"maxItems",
)


def _merge_request_schema(
	existing: dict[str, Any] | None, generated: dict[str, Any], path_params: set[str]
) -> dict[str, Any]:
	"""Add what the Pydantic model says to the schema already in the spec, losing nothing.

	A model cannot show every rule (a validator that makes a field required or limits its
	text is code, not schema), so the base schema's `required`, descriptions and limits stay.
	"""
	if not existing:
		return generated
	merged = copy.deepcopy(existing)
	props = merged.setdefault("properties", {})
	for name, definition in (generated.get("properties") or {}).items():
		if name not in props:
			props[name] = definition
			continue
		for key in ("description", *_LIMIT_KEYS):
			if key in definition and key not in props[name]:
				props[name][key] = definition[key]
	required = [
		r for r in [*merged.get("required", []), *generated.get("required", [])] if r not in path_params
	]
	merged["required"] = list(dict.fromkeys(required))
	if not merged["required"]:
		merged.pop("required")
	return merged


def _apply_api_doc_overlays(doc: dict[str, Any]) -> None:
	"""Overlay @api_doc and @validate_request metadata onto `doc` for migrated endpoints."""
	try:
		import frappe
		from pypika import Table

		if not hasattr(frappe.local, "qb"):
			frappe.local.qb = type(
				"_QB",
				(),
				{"DocType": staticmethod(lambda name, *a, **kw: Table(f"tab{name}"))},
			)()
	except Exception:
		pass

	_align_with_registered_routes(doc)

	schemas = doc.setdefault("components", {}).setdefault("schemas", {})
	for _path, path_item in (doc.get("paths") or {}).items():
		if not isinstance(path_item, dict):
			continue
		path_param_names = {
			p["name"]
			for p in path_item.get("parameters") or []
			if isinstance(p, dict) and p.get("in") == "path"
		}
		for method, op in path_item.items():
			if method not in HTTP_METHODS or not isinstance(op, dict):
				continue
			# Path params are declared per operation as often as on the path itself.
			op_path_params = path_param_names | {
				p["name"] for p in op.get("parameters") or [] if isinstance(p, dict) and p.get("in") == "path"
			}
			legacy = op.get("x-legacy-rpc-method")
			if not isinstance(legacy, str) or not legacy.startswith("oan_a2c."):
				continue
			fn = _resolve_endpoint(legacy)
			if fn is None:
				continue
			meta = api_doc_of(fn)
			if not meta:
				continue
			if meta.get("summary"):
				op["summary"] = meta["summary"]
			if meta.get("description"):
				op["description"] = meta["description"]
			if meta.get("tags"):
				op["tags"] = meta["tags"]
			if meta.get("deprecated"):
				op["deprecated"] = True

			req_schema = _request_schema_of(fn)
			req_ref = (
				(op.get("requestBody") or {})
				.get("content", {})
				.get("application/json", {})
				.get("schema", {})
				.get("$ref")
			)
			if (
				req_schema is not None
				and isinstance(req_ref, str)
				and req_ref.startswith("#/components/schemas/")
			):
				schema_name = req_ref.removeprefix("#/components/schemas/")
				generated = oas30(req_schema.model_json_schema(ref_template="#/components/schemas/{model}"))
				for sub_name, sub_schema in generated.pop("$defs", {}).items():
					schemas.setdefault(sub_name, oas30(sub_schema))
				# Path parameters (e.g. consent_request via consentRequestId) stay in the URL, not body.
				props = generated.get("properties") or {}
				for pname in list(props):
					if pname in op_path_params or (
						pname == "consent_request" and "consentRequestId" in op_path_params
					):
						props.pop(pname, None)
						if "required" in generated and pname in generated["required"]:
							generated["required"] = [r for r in generated["required"] if r != pname]
				if not generated.get("required"):
					generated.pop("required", None)
				generated.pop("title", None)
				schemas[schema_name] = _merge_request_schema(
					schemas.get(schema_name), generated, op_path_params
				)

			resp_model = meta.get("response_model")
			if resp_model is not None:
				resp_schema = oas30(resp_model.model_json_schema(ref_template="#/components/schemas/{model}"))
				for sub_name, sub_schema in resp_schema.pop("$defs", {}).items():
					schemas.setdefault(sub_name, oas30(sub_schema))
				resp_schema.pop("title", None)
				schemas[resp_model.__name__] = resp_schema


def _write_specs(doc: dict[str, Any]) -> None:
	_apply_api_doc_overlays(doc)
	paths = doc.get("paths") or {}
	components_schemas = (doc.get("components") or {}).get("schemas") or {}
	with open(INTERNAL_SPEC_OUTPUT, "w") as f:  # nosemgrep: frappe-security-file-traversal
		f.write("# A2C API -- OpenAPI 3.0.3 (INTERNAL / engineering build artifact)\n")
		f.write("# Carries x-legacy-rpc-method + x-schema-confidence for the gateway/BFF build-out.\n")
		f.write(
			"# Generated from generate_openapi_spec.py -- do not hand-edit; change the generator and re-run.\n"
		)
		yaml.safe_dump(doc, f, sort_keys=False, default_flow_style=False, width=100, allow_unicode=True)

	n_paths = len(paths)
	n_ops = sum(len(v) for v in paths.values())
	print(
		f"wrote {INTERNAL_SPEC_OUTPUT.name}: {n_paths} paths, {n_ops} operations, {len(components_schemas)} schemas",
		file=sys.stderr,
	)

	public_doc = strip_extensions(doc)
	public_doc["info"]["description"] = (
		"REST API for the OpenAgriNet Access to Credit platform, covering bank onboarding, loan "
		"product cataloging, the farmer-facing marketplace, loan underwriting, Fayda national ID "
		"consent capture, and platform notifications.\n\n"
		"This document supersedes the team's original RPC-bridge specification "
		"(`POST /api/method/<dotted.path>` for every operation). Routes, verbs, and per-operation "
		"response schemas here reflect the REST facade design in `A2C_API_REST_Routing_Map.md`.\n\n"
		"Response schemas are typed per operation from the platform's documented request/response "
		"examples; a small number of endpoints without a documented example carry a schema inferred "
		"from the corresponding request shape -- see each schema's own `description` field for a note "
		"where that applies."
	)

	with open(PUBLIC_SPEC_OUTPUT, "w") as f:  # nosemgrep: frappe-security-file-traversal
		f.write("# A2C API -- OpenAPI 3.0.3 (PUBLIC / partner-facing contract)\n")
		f.write(
			f"# Same {n_ops} operations and schemas as openapi_v1.yaml, with internal-only vendor extensions\n"
		)
		f.write(
			"# (x-legacy-rpc-method, x-schema-confidence) removed. Generated from generate_openapi_spec.py.\n"
		)
		yaml.safe_dump(
			public_doc, f, sort_keys=False, default_flow_style=False, width=100, allow_unicode=True
		)

	print(
		f"wrote {PUBLIC_SPEC_OUTPUT.name}: {n_paths} paths, {n_ops} operations, {len(components_schemas)} schemas (extensions stripped)",
		file=sys.stderr,
	)


def main() -> None:
	with open(INTERNAL_SPEC_OUTPUT, encoding="utf-8") as f:  # nosemgrep: frappe-security-file-traversal
		_write_specs(yaml.safe_load(f))


if __name__ == "__main__":
	main()
