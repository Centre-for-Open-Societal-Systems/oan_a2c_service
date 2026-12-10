#!/usr/bin/env python3
"""
generate_openapi_spec.py

Builds openapi_v1.yaml: a real OpenAPI 3.0.3 document for the A2C REST
facade (the design in A2C_API_REST_Routing_Map.md), not the legacy RPC
bridge in the team's original openapi.json.

Request-body schemas are adapted from the team's own original schemas
(loaded straight from their openapi.json -- that part of their spec was
already solid) with path-parameter fields stripped out, since those
fields move into the URL under the REST design.

Response schemas are typed per operation -- fixing the biggest finding
from the architecture review (every response used to resolve to a bare
`data: object`). Confidence varies by source:
  - "confirmed"  -> field-for-field from a documented example response
                    in the workflow guide or consent testing guide.
  - "inferred"   -> no documented response example exists for this call
                    (Catalog Discovery, Farmer Applications, CRM Leads,
                    a few Loan Underwriting reads); shape is a reasonable
                    projection from the matching request schema plus
                    standard audit fields (id/creation/modified), and is
                    flagged in the schema description as such.
Both are marked with the vendor extension `x-schema-confidence` so the
distinction survives in the generated file, not just in this script.
"""

import copy
import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from oan_auth_service.openapi_generator import api_doc_of, oas30

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
ORIGINAL_SPEC_PATH = REPO_ROOT / "docs" / "openapi.json"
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


def _align_with_registered_routes(doc: dict[str, Any]) -> None:
	"""Name path params as the code does, and drop `security: []` from routes that need a login."""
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
				schemas[schema_name] = generated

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


if not ORIGINAL_SPEC_PATH.exists():
	with open(INTERNAL_SPEC_OUTPUT, encoding="utf-8") as f:  # nosemgrep: frappe-security-file-traversal
		_baseline_doc = yaml.safe_load(f)
	if __name__ != "__main__":
		raise ImportError(f"{ORIGINAL_SPEC_PATH} is missing; run this file as a script to refresh the spec")
	_write_specs(_baseline_doc)
	raise SystemExit(0)

with open(ORIGINAL_SPEC_PATH) as f:  # nosemgrep: frappe-security-file-traversal
	ORIGINAL = json.load(f)
ORIGINAL_SCHEMAS = ORIGINAL["components"]["schemas"]


# ---------------------------------------------------------------------------
# Small schema-builder helpers
# ---------------------------------------------------------------------------
def S(**kw):
	return {"type": "string", **kw}


def I(**kw):  # noqa: E743
	return {"type": "integer", **kw}


def N(**kw):
	return {"type": "number", **kw}


def B(**kw):
	return {"type": "boolean", **kw}


def ARR(items, **kw):
	return {"type": "array", "items": items, **kw}


def OBJ(props, required=None, description=None, confidence=None):
	d = {"type": "object", "properties": props}
	if required:
		d["required"] = required
	if description:
		d["description"] = description
	if confidence:
		d["x-schema-confidence"] = confidence
	return d


def REF(name):
	return {"$ref": f"#/components/schemas/{name}"}


def _fix_exclusive_bounds(d):
	"""Pydantic/JSON-Schema-2020-12 emits `exclusiveMinimum`/`exclusiveMaximum`
	as the numeric bound itself. OpenAPI 3.0 (JSON Schema draft-4 dialect)
	requires them as booleans paired with `minimum`/`maximum`. Convert."""
	if not isinstance(d, dict):
		return d
	if isinstance(d.get("exclusiveMinimum"), (int, float)) and not isinstance(
		d.get("exclusiveMinimum"), bool
	):
		d["minimum"] = d.pop("exclusiveMinimum")
		d["exclusiveMinimum"] = True
	if isinstance(d.get("exclusiveMaximum"), (int, float)) and not isinstance(
		d.get("exclusiveMaximum"), bool
	):
		d["maximum"] = d.pop("exclusiveMaximum")
		d["exclusiveMaximum"] = True
	return d


def _fix_regex_pattern(d):
	"""OpenAPI/JSON Schema `pattern` must be an ECMA-262 regex. Pydantic can
	emit Python-only inline flags like `(?i)`, which ECMA-262 doesn't support.
	Expand a leading `(?i)` into per-letter case-insensitive alternation."""
	if isinstance(d, dict) and isinstance(d.get("pattern"), str) and "(?i)" in d["pattern"]:
		pre, _, rest = d["pattern"].partition("(?i)")
		expanded = "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in rest)
		d = dict(d)
		d["pattern"] = pre + expanded
	return d


def clean_original(prop_def):
	"""Convert the team's `anyOf: [{...}, {type: null}]` nullable pattern
	(valid JSON Schema, but not idiomatic OpenAPI 3.0) into `nullable: true`
	on the real type -- one of the polish items from the architecture review.
	Also fixes the draft-2020-12 numeric exclusiveMinimum/Maximum pattern into
	the boolean form OpenAPI 3.0 requires."""
	if isinstance(prop_def, dict) and "anyOf" in prop_def:
		variants = [v for v in prop_def["anyOf"] if v.get("type") != "null"]
		if len(variants) == 1:
			out = dict(variants[0])
			out["nullable"] = True
			if "type" not in out and not out.get("$ref"):
				out["type"] = "string"
			return _fix_regex_pattern(_fix_exclusive_bounds(out))
		return {"type": "string", "nullable": True}
	return (
		_fix_regex_pattern(_fix_exclusive_bounds(dict(prop_def))) if isinstance(prop_def, dict) else prop_def
	)


def adapt_request_schema(original_name, strip_fields=None, new_required=None, rename_props=None):
	"""Pull a request schema from the team's original spec, strip fields that
	become path parameters under the REST design, and clean up nullability."""
	strip_fields = set(strip_fields or [])
	src = ORIGINAL_SCHEMAS[original_name]
	props = {}
	for pname, pdef in src.get("properties", {}).items():
		if pname in strip_fields:
			continue
		outname = (rename_props or {}).get(pname, pname)
		props[outname] = clean_original(pdef)
	required = [r for r in src.get("required", []) if r not in strip_fields]
	if new_required is not None:
		required = new_required
	return OBJ(props, required=required or None)


# Nested object schemas that the original spec's request schemas $ref into
# (e.g. SingleProductSchema.product_meta -> ProductMetaSchema). adapt_request_schema
# copies those $refs verbatim, so the referenced schemas must also be carried
# over into this document's components -- otherwise the $ref dangles.
SUBSCHEMAS = {}


def adapt_full_schema(original_name, outname=None):
	"""Copy an original schema (all properties, no stripping) with nullability
	cleaned up, for schemas that are only ever referenced as a nested object
	(never used directly as a request or response body)."""
	src = ORIGINAL_SCHEMAS[original_name]
	props = {pname: clean_original(pdef) for pname, pdef in src.get("properties", {}).items()}
	SUBSCHEMAS[outname or original_name] = OBJ(props, required=src.get("required") or None)


adapt_full_schema("FarmerInfoSchema")
adapt_full_schema("ConsentInfoSchema")
adapt_full_schema("ProductMetaSchema")
adapt_full_schema("SingleProductSchema")


MSG = OBJ({"message": S()}, required=["message"])

# ---------------------------------------------------------------------------
# Response DATA schemas (the `data` field inside the envelope), confirmed
# from documented examples unless noted.
# ---------------------------------------------------------------------------
DATA_SCHEMAS = {}


def data(name, schema):
	DATA_SCHEMAS[name] = schema
	return name


data("MessageData", MSG)

# --- Programme Dashboards ---
data(
	"DashboardChartRows",
	ARR(
		{"type": "object", "additionalProperties": True},
		description="Aggregate rows for one chart. Columns depend on the chart; no row carries "
		"a record identifier or personal data.",
	),
)

# --- Domain 01: Identity & Access ---
# Auth endpoints are served by oan_auth_service; these mirror its contract.
_TOKEN_PAIR = {
	"type": "object",
	"properties": {
		"access_token": {"type": "string", "description": "Short-lived JWT access token"},
		"refresh_token": {
			"type": "string",
			"description": "Single-use cryptographically secure refresh token",
		},
		"token_type": {"type": "string", "example": "Bearer"},
		"expires_in": {
			"type": "integer",
			"example": 900,
			"description": "Access token expiration in seconds",
		},
		"user": {
			"type": "string",
			"example": "USR-0001",
			"description": "Canonical user ID or synthetic email",
		},
		"roles": {"type": "array", "items": {"type": "string"}, "description": "Roles assigned to this user"},
		"scope": {
			"type": "array",
			"items": {"type": "string"},
			"nullable": True,
			"description": "Narrowed token scope if requested",
		},
	},
	"required": ["access_token", "refresh_token", "token_type", "expires_in", "user", "roles"],
	"description": "Access token and refresh token pair",
}
_LOGOUT = {
	"type": "object",
	"properties": {"revoked": {"type": "boolean", "description": "Whether the refresh token was revoked"}},
	"required": ["revoked"],
}
_USER_ME = {
	"type": "object",
	"properties": {
		"user": {"type": "string", "description": "Unique User ID / internal handle"},
		"first_name": {"type": "string", "nullable": True},
		"last_name": {"type": "string", "nullable": True},
		"full_name": {"type": "string", "description": "Full display name"},
		"login_email": {
			"type": "string",
			"format": "email",
			"nullable": True,
			"description": "Authoritative login email",
		},
		"mobile_no": {
			"type": "string",
			"nullable": True,
			"description": "Primary contact mobile number in E.164 format",
		},
		"country_code": {
			"type": "string",
			"example": "+251",
			"nullable": True,
			"description": "E.164 country dialing code",
		},
		"phone_number": {
			"type": "string",
			"example": "911223344",
			"nullable": True,
			"description": "National subscriber phone number",
		},
		"roles": {"type": "array", "items": {"type": "string"}, "description": "List of assigned roles"},
		"profiles": {
			"type": "object",
			"properties": {},
			"additionalProperties": True,
			"description": "App-specific profiles from on_user_profile hooks. a2c "
			"adds `profiles.a2c` with `user_type` (bank_admin, "
			"bank_agent, dev_agent, marketplace, farmer, unknown) and, for bank users, `bank`, "
			"`bank_id`, `bank_code`, `bank_name`, `bank_status`.",
		},
	},
	"required": ["user", "full_name", "roles"],
	"description": "Introspected user identity and profile claims",
}
data("TokenPairData", _TOKEN_PAIR)
data(
	"RegisterData",
	{
		"type": "object",
		"properties": {
			"user": {
				"type": "string",
				"example": "USR-0001",
				"description": "Canonical user ID or synthetic email",
			},
			"roles": {
				"type": "array",
				"items": {"type": "string"},
				"description": "Roles assigned to this user",
			},
		},
		"required": ["user", "roles"],
		"description": "The created account. No tokens are issued; sign in to obtain them.",
	},
)
data("LogoutData", _LOGOUT)
data("UserMeData", _USER_ME)
data(
	"IAMProvidersData",
	{
		"type": "object",
		"properties": {
			"providers": {
				"type": "array",
				"items": {
					"type": "object",
					"properties": {
						"key": {
							"type": "string",
							"example": "agent",
							"description": "`local` is this app's own login form",
						},
						"label": {"type": "string", "example": "Agent"},
						"icon_url": {"type": "string", "description": "Empty if the option has no icon"},
					},
					"required": ["key", "label", "icon_url"],
				},
				"description": "Enabled login options (`OAN IAM Service` rows) in display order",
			},
			"default_provider": {
				"type": "string",
				"nullable": True,
				"description": "Key of the only enabled IAM login option, else null",
			},
		},
		"required": ["providers", "default_provider"],
	},
)
data(
	"IAMLoginData",
	{
		"type": "object",
		"properties": {
			"redirect_url": {"type": "string", "description": "Identity provider URL to send the browser to"},
			"iam": {"type": "string", "example": "agent", "description": "Key of the login option started"},
			"cookie_prefix": {
				"type": "string",
				"nullable": True,
				"description": "After the callback the access token is in the `<cookie_prefix>X-Access-Token` cookie",
			},
		},
		"required": ["redirect_url", "iam"],
	},
)
data(
	"ProfileData",
	OBJ(
		{
			"email": S(),
			"full_name": S(),
			"phone_number": S(nullable=True),
			"language": S(nullable=True, enum=["en", "am", "om"]),
			"user_image": S(nullable=True),
			"gender": S(nullable=True),
		}
	),
)

# --- Domain 02: Bank Onboarding & Administration ---
data(
	"BankRegisteredData",
	OBJ({"message": S(), "bank_code": S(), "bank_id": S()}, required=["message", "bank_code", "bank_id"]),
)
bank_profile_props = {
	"bank_id": S(),
	"bank_code": S(),
	"bank_name": S(),
	"brand_name": S(nullable=True),
	"entity_type": S(),
	"status": S(),
	"website": S(nullable=True),
	"logo": S(nullable=True),
	"registered_street": S(),
	"registered_region": S(),
	"registered_country": S(),
	"registered_postal_code": S(),
	"registered_email": S(),
	"registered_phone": S(),
	"registered_kebele_village": S(nullable=True),
	"registered_woreda_district": S(nullable=True),
	"registered_zone": S(nullable=True),
}
data(
	"BankProfileData",
	OBJ(
		bank_profile_props,
		description="Fields drawn from the register/update request schemas; the workflow guide does not show a get_bank_profile example response.",
		confidence="inferred",
	),
)
data("FileUploadData", OBJ({"message": S(), "file_url": S()}, required=["message", "file_url"]))
team_member = OBJ(
	{
		"name": S(description="Email, used as the user's document name"),
		"email": S(),
		"first_name": S(),
		"enabled": I(enum=[0, 1]),
		"last_active": S(format="date-time", nullable=True),
		"role": S(),
		"must_change_password": B(),
	}
)
data("TeamMember", team_member)
data("TeamListData", OBJ({"users": ARR(REF("TeamMember"))}, required=["users"]))
data(
	"DashboardStatsData",
	OBJ(
		{
			"stats": OBJ(
				{
					"total_products": I(),
					"active_products": I(),
					"total_applications": I(),
					"pending_applications": I(),
					"approved_applications": I(),
					"total_approved_amount": N(),
				}
			)
		},
		required=["stats"],
	),
)

# --- Domain 03: Bank Cataloging ---
data("ProductMeta", OBJ({"meta_key": S(), "meta_value": S()}, required=["meta_key", "meta_value"]))
product_summary_props = {
	"name": S(description="Product document id, e.g. PROD-2026-0001"),
	"product_name": S(),
	"slug": S(),
	"status": S(enum=["Pending Approval", "Active", "Rejected", "Archived"]),
	"bank": S(),
	"bank_name": S(nullable=True),
	"min_interest_rate": N(),
	"max_interest_rate": N(nullable=True),
	"min_amount": N(nullable=True),
	"max_amount": N(),
	"tenure_months": I(),
	"image": S(nullable=True),
	"categories": ARR(S()),
	"applications_count": I(),
	"creation": S(format="date-time"),
}
data("ProductSummary", OBJ(product_summary_props))
product_detail_props = dict(product_summary_props)
product_detail_props.update(
	{
		"description": S(nullable=True),
		"modified": S(format="date-time"),
		"is_saved": B(),
		"product_meta": ARR(REF("ProductMeta")),
		"tags": ARR(S()),
		"attributes": OBJ(
			{}, description="Map of attribute code to selected term values, e.g. crop_type: [wheat, maize]"
		),
	}
)
data("ProductDetail", OBJ(product_detail_props))
data("ProductListData", OBJ({"products": ARR(REF("ProductSummary"))}, required=["products"]))
data("ProductDetailData", OBJ({"product": REF("ProductDetail")}, required=["product"]))
data("ProductCreateData", OBJ({"message": S(), "product_ids": ARR(S())}, required=["message", "product_ids"]))
data(
	"ProductMutationData",
	OBJ({"message": S(), "product_id": S(), "status": S(nullable=True)}, required=["message", "product_id"]),
)
data(
	"ProductAuditEvent",
	OBJ(
		{
			"name": S(),
			"creation": S(format="date-time"),
			"event_type": S(),
			"from_status": S(nullable=True),
			"to_status": S(nullable=True),
			"event_title": S(),
			"event_description": S(),
			"reason": S(nullable=True),
			"performed_by": S(),
		}
	),
)
data("ProductAuditData", OBJ({"comment": ARR(REF("ProductAuditEvent"))}, required=["comment"]))
data(
	"TaxonomyTerm",
	OBJ(
		{"term_id": S(), "term_name": S(), "parent_category": S(nullable=True)},
		required=["term_id", "term_name"],
	),
)
data(
	"TagTerm",
	OBJ(
		{"term_id": S(), "term_name": S(), "description": S(nullable=True)}, required=["term_id", "term_name"]
	),
)
data(
	"AttributeTerm",
	OBJ({"term_id": S(), "term_name": S(), "values": ARR(S())}, required=["term_id", "term_name"]),
)
data("CategoryListData", OBJ({"categories": ARR(REF("TaxonomyTerm"))}, required=["categories"]))
data(
	"AdministrativeAreaListData",
	OBJ(
		{
			"areas": ARR(
				OBJ({"area_id": S(), "area_name": S(), "code": S(), "path_code": S(), "level_name": S()})
			),
			"count": I(),
		},
		required=["areas"],
		description="Areas of one tier; the other fields echo the query.",
		confidence="inferred",
	),
)
data("TagListData", OBJ({"tags": ARR(REF("TagTerm"))}, required=["tags"]))
data(
	"AttributeListData",
	OBJ(
		{"attributes": ARR(REF("AttributeTerm"))},
		required=["attributes"],
		description="Attribute term example values not shown in source docs; array wrapper inferred to match categories/tags.",
		confidence="inferred",
	),
)
data(
	"TermCreatedData",
	OBJ(
		{"message": S(), "term_id": S()},
		required=["message", "term_id"],
		description="create_category/create_tag/create_attribute_term response not shown in source docs; modeled on the create_product pattern.",
		confidence="inferred",
	),
)
pipeline_stage_props = {
	"name": S(description="Stage document id, e.g. STG-0001"),
	"bank": S(),
	"stage_id": S(),
	"label": S(),
	"archetype_state": S(enum=["In Transition", "Completed", "Rejected"]),
	"sequence": I(),
	"external_code": S(nullable=True),
	"description": S(nullable=True),
	"application_count": I(),
	"creation": S(format="date-time"),
	"modified": S(format="date-time"),
}
data("PipelineStage", OBJ(pipeline_stage_props))
data(
	"PipelineStageListData",
	OBJ({"stages": ARR(REF("PipelineStage")), "bank": S()}, required=["stages", "bank"]),
)
data(
	"PipelineStageCreateData",
	OBJ(
		{
			"name": S(),
			"stage_id": S(),
			"label": S(),
			"archetype_state": S(),
			"sequence": I(),
			"external_code": S(nullable=True),
		},
		required=["name", "stage_id", "label", "archetype_state", "sequence"],
	),
)

# --- Domain 04: Catalog Discovery (not documented with response examples) ---
data(
	"CatalogProduct",
	OBJ(
		product_summary_props,
		description="Public storefront view of a loan product; assumed to mirror ProductSummary.",
		confidence="inferred",
	),
)
data(
	"CatalogListData",
	OBJ({"products": ARR(REF("CatalogProduct"))}, required=["products"], confidence="inferred"),
)
data(
	"BankStorefrontData",
	OBJ(
		{
			"bank_id": S(),
			"bank_name": S(),
			"brand_name": S(nullable=True),
			"logo": S(nullable=True),
			"website": S(nullable=True),
			"region": S(nullable=True),
			"description": S(nullable=True),
			"active_products_count": I(nullable=True),
		},
		required=["bank_id", "bank_name"],
		description="Not documented with a response example; inferred from bank profile fields.",
		confidence="inferred",
	),
)
data(
	"CatalogFacetsData",
	OBJ(
		{
			"categories": ARR(S()),
			"tags": ARR(S()),
			"regions": ARR(S()),
			"interest_rate_range": OBJ({"min": N(), "max": N()}),
			"amount_range": OBJ({"min": N(), "max": N()}),
		},
		description="Not documented with a response example; inferred from FarmerCatalogSchema's filter fields.",
		confidence="inferred",
	),
)
data(
	"SavedProductsData",
	OBJ({"products": ARR(REF("CatalogProduct"))}, required=["products"], confidence="inferred"),
)
data(
	"FarmerDashboardData",
	OBJ(
		{
			"applications_count": I(),
			"active_applications": I(),
			"saved_products_count": I(),
			"unread_notifications": I(),
		},
		description="Not documented with a response example; a reasonable projection of what a dashboard summary would surface.",
		confidence="inferred",
	),
)

# --- Domain 05: Applications (Farmer self-service) -- not documented ---
farmer_app_props = {
	"name": S(description="Application document id"),
	"loan_product": S(),
	"loan_product_name": S(nullable=True),
	"requested_amount": N(),
	"loan_reason": S(nullable=True),
	"consent_request": S(nullable=True),
	"status": S(enum=["Active", "In Transition"]),
	"creation": S(format="date-time"),
}
data("FarmerApplication", OBJ(farmer_app_props, confidence="inferred"))
data(
	"FarmerApplicationListData",
	OBJ({"applications": ARR(REF("FarmerApplication"))}, required=["applications"], confidence="inferred"),
)
data(
	"FarmerApplicationData",
	OBJ({"application": REF("FarmerApplication")}, required=["application"], confidence="inferred"),
)
data(
	"FarmerApplicationCreatedData",
	OBJ(
		{"message": S(), "application_id": S()}, required=["message", "application_id"], confidence="inferred"
	),
)

# --- Domain 06: CRM Leads & Field Ops -- not documented ---
lead_props = {
	"name": S(description="Lead document id"),
	"phone_number": S(),
	"first_name": S(nullable=True),
	"last_name": S(nullable=True),
	"email": S(nullable=True),
	"lead_source": S(nullable=True, enum=["Missed Call", "IVR", "SMS", "Agent Entry"]),
	"external_id": S(nullable=True),
	"status": S(),
	"assigned_to": S(nullable=True),
	"creation": S(format="date-time"),
}
data("Lead", OBJ(lead_props, confidence="inferred"))
data("LeadListData", OBJ({"leads": ARR(REF("Lead"))}, required=["leads"], confidence="inferred"))
data(
	"LeadSummaryData",
	OBJ({"total": I(), "by_status": OBJ({}, description="Status label -> count")}, confidence="inferred"),
)
data(
	"LeadMetadataData",
	OBJ({"statuses": ARR(S()), "lead_sources": ARR(S()), "loan_types": ARR(S())}, confidence="inferred"),
)
data("AssignableUser", OBJ({"email": S(), "full_name": S(), "role": S()}))
data(
	"AssignableUsersData",
	OBJ({"users": ARR(REF("AssignableUser"))}, required=["users"], confidence="inferred"),
)
data(
	"LeadCommentData",
	OBJ({"message": S(), "comment_id": S(nullable=True)}, required=["message"], confidence="inferred"),
)
data(
	"LeadTimelineEvent",
	OBJ(
		{
			"event_type": S(),
			"content": S(nullable=True),
			"performed_by": S(nullable=True),
			"creation": S(format="date-time"),
		}
	),
)
data(
	"LeadTimelineData",
	OBJ({"timeline": ARR(REF("LeadTimelineEvent"))}, required=["timeline"], confidence="inferred"),
)
data(
	"LeadCallLog",
	OBJ(
		{
			"call_id": S(),
			"direction": S(nullable=True),
			"duration_seconds": I(nullable=True),
			"creation": S(format="date-time"),
		}
	),
)
data(
	"LeadCallLogsData",
	OBJ({"call_logs": ARR(REF("LeadCallLog"))}, required=["call_logs"], confidence="inferred"),
)
data(
	"CreditInfo",
	OBJ(
		{
			"name": S(),
			"lead_id": S(),
			"loan_type": S(nullable=True),
			"loan_amount": N(),
			"purpose_message": S(),
			"loan_product": S(),
		}
	),
)
data(
	"LeadCreditInfoListData",
	OBJ({"credit_info": ARR(REF("CreditInfo"))}, required=["credit_info"], confidence="inferred"),
)
data(
	"LeadCreditInfoCreatedData",
	OBJ({"message": S(), "name": S()}, required=["message", "name"], confidence="inferred"),
)
data(
	"VisitSchedule",
	OBJ(
		{
			"name": S(),
			"lead_id": S(),
			"visit_date": S(format="date"),
			"visit_time": S(),
			"region": S(),
			"zone": S(),
			"woreda": S(),
			"kebele": S(),
			"meeting_location": S(nullable=True),
			"notes": S(nullable=True),
			"status": S(enum=["Scheduled", "Completed", "Cancelled", "Missed"]),
		}
	),
)
data(
	"VisitScheduleListData",
	OBJ({"visits": ARR(REF("VisitSchedule"))}, required=["visits"], confidence="inferred"),
)
data(
	"VisitScheduleCreatedData",
	OBJ({"message": S(), "name": S()}, required=["message", "name"], confidence="inferred"),
)

# --- Domain 07: Loan Underwriting ---
data(
	"LoanApplicationSummary",
	OBJ(
		{
			"name": S(),
			"farmer_name": S(),
			"phone_number": S(),
			"loan_product": S(),
			"loan_amount": N(),
			"status": S(),
			"stage_id": S(),
			"stage_label": S(),
			"current_step": I(),
			"assigned_loan_officer": S(nullable=True),
			"region": S(nullable=True),
			"woreda": S(nullable=True),
			"kebele": S(nullable=True),
			"creation": S(format="date-time"),
		}
	),
)
data("LoanApplicationListData", OBJ({"loans": ARR(REF("LoanApplicationSummary"))}, required=["loans"]))
data(
	"LoanSummaryData",
	OBJ(
		{
			"total_applications": I(),
			"in_transition": I(),
			"completed": I(),
			"rejected": I(),
			"total_disbursed_amount": N(),
		},
		required=["total_applications", "in_transition", "completed", "rejected", "total_disbursed_amount"],
	),
)
data(
	"LoanMetadataData",
	OBJ(
		{"statuses": ARR(S())},
		description="Dropdown status options; exact field name not shown in source docs.",
		confidence="inferred",
	),
)
data(
	"LoanApplicationCreatedData",
	OBJ(
		{"message": S(), "application_id": S()}, required=["message", "application_id"], confidence="inferred"
	),
)
full_profile_props = {
	"application_id": S(),
	"lead_id": S(),
	"first_name": S(),
	"last_name": S(),
	"phone_number": S(),
	"farmer_id": S(nullable=True),
	"consent_id": S(nullable=True),
	"loan_type": S(nullable=True),
	"loan_product": S(),
	"loan_product_name": S(nullable=True),
	"loan_amount": N(),
	"loan_reason": S(nullable=True),
	"status": S(),
	"stage_id": S(),
	"sequence": I(),
	"is_terminal": B(),
	"is_successful": B(),
	"current_step": I(),
	"loan_officer": S(nullable=True),
	"creation": S(format="date-time"),
}
data(
	"LoanApplicationFullProfileData",
	OBJ(
		full_profile_props,
		description="Flat object -- there are no nested personal/farm_details/crops groupings.",
	),
)
data(
	"LoanApplicationBasicProfileData",
	OBJ(
		{
			"lead_id": S(),
			"email": S(nullable=True),
			"region": S(nullable=True),
			"woreda": S(nullable=True),
			"kebele": S(nullable=True),
		},
		required=["lead_id"],
		description="Not documented with a response example; mirrors update_basic_profile's request fields.",
		confidence="inferred",
	),
)
data(
	"SupportingDocument",
	OBJ(
		{"file_id": S(), "filename": S(), "file_url": S(nullable=True), "uploaded_at": S(format="date-time")}
	),
)
data(
	"SupportingDocumentListData",
	OBJ({"documents": ARR(REF("SupportingDocument"))}, required=["documents"], confidence="inferred"),
)
data(
	"SupportingDocumentUploadData",
	OBJ(
		{"message": S(), "files": ARR(REF("SupportingDocument"))},
		required=["message", "files"],
		confidence="inferred",
	),
)

# --- Domain 08: Consent Management ---
data(
	"ConsentFarmerRecord",
	OBJ(
		{
			"id": I(),
			"name": S(),
			"farmer_id": S(nullable=True),
			"phone": S(nullable=True),
			"reg_ids": ARR(S()),
			"profile_image_url": S(nullable=True),
			"otp_identifier": S(nullable=True),
			"otp_identifier_type": S(nullable=True),
			"otp_identifier_source": S(nullable=True),
			"otp_available": B(),
		},
		required=["id", "name"],
	),
)
data("FarmerSearchData", OBJ({"farmers": ARR(REF("ConsentFarmerRecord"))}, required=["farmers"]))
data("ConsentReason", OBJ({"id": I(), "name": S(), "description": S(nullable=True)}, required=["id", "name"]))
data("AllowedField", OBJ({"id": I(), "name": S(), "code": S()}, required=["id", "name", "code"]))
data(
	"OtpRequestData",
	OBJ(
		{
			"transaction_id": S(),
			"masked_mobile": S(nullable=True),
			"masked_email": S(nullable=True),
			"identifier_type": S(nullable=True),
			"identifier_source": S(nullable=True),
		},
		required=["transaction_id"],
	),
)
data(
	"OtpVerifyData",
	OBJ(
		{
			"transaction_id": S(),
			"masked_mobile": S(nullable=True),
			"verified_at": S(format="date-time"),
		},
		required=["transaction_id", "verified_at"],
	),
)
data(
	"ConsentSubmitData",
	OBJ(
		{
			"consent_id": I(),
			"status": S(),
			"auto_approved": B(),
			"auto_approval_failed": B(),
			"auto_approve_method": S(nullable=True),
			"error_details": S(nullable=True),
		},
		required=["consent_id", "status"],
	),
)
data("ConsentWebhookAckData", OBJ({"message": S()}, required=["message"], confidence="inferred"))

# --- Domain 09: Notifications ---
# Notification endpoints are served by oan_auth_service; these mirror its contract.
data(
	"NotificationItem",
	OBJ(
		{
			"id": S(),
			"subject": S(),
			"message": S(nullable=True, description="May contain HTML: sanitize before rendering."),
			"type": S(),
			"document_type": S(nullable=True),
			"document_name": S(nullable=True),
			"read": B(),
			"created_at": S(format="date-time"),
		},
		required=["id", "subject", "read", "created_at"],
	),
)
data(
	"NotificationListData",
	OBJ(
		{"unread_count": I(), "notifications": ARR(REF("NotificationItem"))},
		required=["unread_count", "notifications"],
	),
)
data("NotificationUpdateData", OBJ({"updated": I()}, required=["updated"]))
data("NotificationDeleteData", OBJ({"deleted": I()}, required=["deleted"]))

# --- Domain 10: Inbound Webhooks ---
data(
	"LeadInboundData",
	OBJ({"message": S(), "lead_id": S()}, required=["message", "lead_id"], confidence="inferred"),
)

# ---------------------------------------------------------------------------
# Request body schemas: adapted from the team's originals, path-param fields
# stripped since they move into the URL under the REST design.
# ---------------------------------------------------------------------------
REQ = {}
# Auth request bodies mirror oan_auth_service.
_REGISTER = {
	"type": "object",
	"properties": {
		"password": {
			"type": "string",
			"format": "password",
			"minLength": 8,
			"maxLength": 128,
			"description": "Password meeting complexity requirements (at least 8 "
			"characters with letters, numbers, and special "
			"characters)",
		},
		"full_name": {
			"type": "string",
			"minLength": 1,
			"maxLength": 140,
			"description": "Full name of user or organization",
		},
		"email": {
			"type": "string",
			"format": "email",
			"nullable": True,
			"description": "Login email address",
		},
		"phone_number": {
			"type": "string",
			"nullable": True,
			"description": "Phone number. Can be full international E.164 "
			"format (e.g. +251911223344) or national "
			"subscriber digits when country_code is provided.",
		},
		"country_code": {
			"type": "string",
			"example": "+251",
			"nullable": True,
			"description": "Optional country dialing code (e.g. +251, +91). "
			"When provided, phone_number is treated as "
			"national digits.",
		},
		"role": {"type": "string", "nullable": True, "description": "Singular role to request"},
		"roles": {
			"type": "array",
			"items": {"type": "string"},
			"nullable": True,
			"description": "Multiple roles to request",
		},
	},
	"additionalProperties": True,
	"required": ["password", "full_name"],
	"description": "Payload for registering a new user account with email or phone_number. When "
	"country_code is provided, phone_number is treated as the national subscriber "
	"number; otherwise, it must be in full international E.164 format.",
}
_LOGIN = {
	"type": "object",
	"properties": {
		"usr": {
			"type": "string",
			"minLength": 1,
			"description": "Login identifier: email, mobile number, or User ID",
		},
		"pwd": {"type": "string", "format": "password", "minLength": 1, "description": "Account password"},
		"remember_me": {
			"type": "boolean",
			"default": False,
			"description": "Extend refresh token lifetime to 90 days",
		},
		"scope": {
			"type": "string",
			"nullable": True,
			"description": "Optional scope narrowing: comma-separated list of roles",
		},
	},
	"required": ["usr", "pwd"],
	"description": "Credentials to authenticate and obtain token pair",
}
_REFRESH = {
	"type": "object",
	"properties": {
		"refresh_token": {"type": "string", "minLength": 1, "description": "Active single-use refresh token"}
	},
	"required": ["refresh_token"],
	"description": "Refresh token exchange payload",
}
_LOGOUT_REQ = {
	"type": "object",
	"properties": {
		"refresh_token": {"type": "string", "minLength": 1, "description": "Active refresh token to revoke"}
	},
	"required": ["refresh_token"],
	"description": "Revoke refresh token session",
}
_FORGOT = {
	"type": "object",
	"properties": {
		"usr": {
			"type": "string",
			"minLength": 1,
			"description": "Login handle (email or phone number) to initiate recovery",
		}
	},
	"required": ["usr"],
	"description": "Password recovery initiation request",
}
_RESET = {
	"type": "object",
	"properties": {
		"new_password": {
			"type": "string",
			"format": "password",
			"minLength": 8,
			"maxLength": 128,
			"description": "New account password (min 8 chars, letters, numbers, symbols)",
		},
		"key": {"type": "string", "nullable": True, "description": "Reset token key received via email link"},
		"usr": {
			"type": "string",
			"nullable": True,
			"description": "Login identifier (used alongside SMS OTP)",
		},
		"otp": {
			"type": "string",
			"nullable": True,
			"description": "Numeric one-time verification code received via SMS",
		},
	},
	"required": ["new_password"],
	"description": "Password reset completion payload. Provide either `key` OR (`usr` and `otp`).",
}
_INITIAL = {
	"type": "object",
	"properties": {
		"usr": {
			"type": "string",
			"minLength": 1,
			"description": "Login identifier: email, mobile number, or User ID",
		},
		"current_password": {
			"type": "string",
			"format": "password",
			"minLength": 1,
			"description": "The temporary password",
		},
		"new_password": {
			"type": "string",
			"format": "password",
			"minLength": 8,
			"maxLength": 128,
			"description": "The account holder's own password (min 8 chars, "
			"letters, numbers, symbols). Must differ from the "
			"temporary one.",
		},
	},
	"required": ["usr", "current_password", "new_password"],
	"description": "Replace a temporary password. No token is needed or issued; sign in afterwards.",
}
REQ["RegisterRequest"] = _REGISTER
REQ["LoginRequest"] = _LOGIN
REQ["TokenRefreshRequest"] = _REFRESH
REQ["LogoutRequest"] = _LOGOUT_REQ
REQ["ForgotPasswordRequest"] = _FORGOT
REQ["ResetPasswordRequest"] = _RESET
REQ["InitialPasswordRequest"] = _INITIAL
REQ["IAMLoginRequest"] = {
	"type": "object",
	"properties": {
		"key": {
			"type": "string",
			"maxLength": 64,
			"description": "Key of an enabled login option, e.g. `agent`. Optional if only one IAM option is enabled.",
		},
		"return_url": {
			"type": "string",
			"minLength": 1,
			"maxLength": 2048,
			"description": "Absolute http(s) URL IAM sends the browser to after login",
		},
	},
	"required": ["return_url"],
}
REQ["ChangePasswordRequest"] = adapt_request_schema("ChangePasswordSchema")
REQ["UpdateProfileRequest"] = adapt_request_schema("UpdateProfileSchema")
# A2C-598: added here because the original-spec snapshot predates it.
REQ["UpdateProfileRequest"]["description"] = (
	"Not accepted: My Profile is read-only for every user (A2C-598). Any request is refused "
	'with 403 PROFILE_NOT_EDITABLE "Profile cannot be edited." and nothing is saved. The fields '
	"below are what the endpoint used to take."
)

REQ["RegisterBankRequest"] = adapt_request_schema("RegisterBankSchema")
REQ["UpdateBankProfileRequest"] = adapt_request_schema("UpdateBankProfileSchema")

# A2C-596: the messages the bank profile rules return (a2c_marketplace/bank_profile.py).
# Added here because the original-spec snapshot predates them.
_POSTAL_CODE_RULE = (
	f'4 to 6 digits (0-9), surrounding spaces trimmed. Invalid: "Postal code must be 4{chr(0x2013)}6 digits."'
)
REQ["RegisterBankRequest"]["properties"]["registered_postal_code"]["description"] = (
	f'Required. {_POSTAL_CODE_RULE}; missing or blank: "Postal code is required."'
)
REQ["UpdateBankProfileRequest"]["properties"]["registered_postal_code"]["description"] = (
	f'Left out means unchanged. {_POSTAL_CODE_RULE}; blank: "Postal code is required."'
)
# A2C-597: the tax registration number (bank_code) rule. Set in full because the
# snapshot has the old 2-140 limits and no bank_code on the profile update at all.
_TIN_RULE = (
	"Tax registration number (TIN): 9 to 10 digits (0-9), no spaces or special characters; "
	"surrounding spaces trimmed, saved as entered. Invalid: 400 VALIDATION_ERROR with "
	f'details.bank_code "Tax registration number must be 9{chr(0x2013)}10 digits, with no '
	'spaces or special characters."'
)
_TIN_SCHEMA = {"type": "string", "minLength": 9, "maxLength": 10, "pattern": "^[0-9]{9,10}$"}
REQ["RegisterBankRequest"]["properties"]["bank_code"] = {
	**_TIN_SCHEMA,
	"title": "Bank Code",
	"description": f'Required. {_TIN_RULE}; missing or blank: "Tax registration number is required."',
}
_TIN_UPDATE_DESCRIPTION = (
	f'Left out means unchanged. {_TIN_RULE}; blank: "Tax registration number is required." '
	'A TIN already used by another bank: "This registration number is already in use."'
)
REQ["UpdateBankProfileRequest"]["properties"] = {
	"bank_code": {**_TIN_SCHEMA, "nullable": True, "description": _TIN_UPDATE_DESCRIPTION},
	**REQ["UpdateBankProfileRequest"]["properties"],
}
REQ["RegisterBankRequest"]["properties"]["registered_email"]["description"] = (
	"Work email. Must equal the email of the caller's account (case ignored), else 400 "
	'VALIDATION_ERROR with details.registered_email "Work email must match your account '
	"email.\" The account's value is saved."
)
REQ["RegisterBankRequest"]["properties"]["registered_phone"]["description"] = (
	"Phone number (E.164). Must equal the caller's account mobile number, else 400 "
	'VALIDATION_ERROR with details.registered_phone "Phone number must match your account '
	'phone number."'
)
REQ["UpdateBankStatusRequest"] = adapt_request_schema("UpdateBankStatusSchema", strip_fields=["bank_code"])
REQ["UploadKycRequest"] = adapt_request_schema("UploadKycSchema")
REQ["UploadImageRequest"] = adapt_request_schema("UploadImageSchema")
REQ["SaveOrgContactsRequest"] = adapt_request_schema("SaveOrgContactsSchema")
REQ["InviteTeamMemberRequest"] = adapt_request_schema("InviteTeamMemberSchema")
REQ["UpdateTeamMemberRequest"] = adapt_request_schema("UpdateUserSchema", strip_fields=["email"])
REQ["ResetMemberPasswordRequest"] = adapt_request_schema("ResetMemberPasswordSchema", strip_fields=["email"])

REQ["CreateProductRequest"] = adapt_request_schema("CreateProductSchema")


# A2C-570: Loan Type (categories, at least one) and tags are sent with the product.
# Added here because the original-spec snapshot predates these fields.
def _product_term_props():
	return {
		"categories": ARR(
			S(maxLength=140, minLength=1),
			description="Loan Type: A2C Term Category ids. Required, at least one.",
			nullable=True,
		),
		"tags": ARR(S(maxLength=140, minLength=1), description="A2C Term Tag ids.", nullable=True),
	}


REQ["CreateProductRequest"]["properties"].update(_product_term_props())
SUBSCHEMAS["SingleProductSchema"]["properties"].update(_product_term_props())
SUBSCHEMAS["SingleProductSchema"]["properties"]["categories"].pop("nullable")
SUBSCHEMAS["SingleProductSchema"]["properties"]["categories"]["minItems"] = 1
SUBSCHEMAS["SingleProductSchema"]["required"].append("categories")
REQ["UpdateProductRequest"] = adapt_request_schema("UpdateProductSchema", strip_fields=["product_id"])
REQ["SetProductStatusRequest"] = adapt_request_schema("SetProductStatusSchema", strip_fields=["product_id"])
REQ["SetProductCategoriesRequest"] = adapt_request_schema("SetTermsSchema", strip_fields=["product_id"])
REQ["SetProductTagsRequest"] = adapt_request_schema("SetTermsSchema", strip_fields=["product_id"])
# A2C-570: the Loan Type cannot be cleared on edit either (tags can). Copy first:
# both requests come from SetTermsSchema and may share the property dict.
_category_ids = REQ["SetProductCategoriesRequest"]["properties"]["term_ids"]
REQ["SetProductCategoriesRequest"]["properties"]["term_ids"] = {**_category_ids, "minItems": 1}
REQ["SetProductAttributesRequest"] = adapt_request_schema("SetAttributesSchema", strip_fields=["product_id"])
REQ["CreateCategoryRequest"] = adapt_request_schema("CreateCategorySchema")
REQ["CreateTagRequest"] = adapt_request_schema("CreateTagSchema")
REQ["CreateAttributeTermRequest"] = adapt_request_schema("CreateTermSchema")
REQ["AddPipelineStageRequest"] = OBJ(
	{
		"label": S(),
		"archetype_state": S(enum=["In Transition", "Completed", "Rejected"]),
		"sequence": I(nullable=True),
		"external_code": S(nullable=True),
		"description": S(nullable=True),
	},
	required=["label", "archetype_state"],
)
REQ["SyncPipelineStagesRequest"] = OBJ(
	{
		"stages": ARR(
			OBJ(
				{
					"stage_id": S(nullable=True, description="Omit when adding a new stage"),
					"label": S(),
					"archetype_state": S(enum=["In Transition", "Completed", "Rejected"]),
					"sequence": I(),
				},
				required=["label", "archetype_state", "sequence"],
			)
		),
	},
	required=["stages"],
)

REQ["CreateApplicationRequest"] = adapt_request_schema("CreateFarmerApplicationSchema")
REQ["UpdateApplicationRequest"] = adapt_request_schema(
	"UpdateFarmerApplicationSchema", strip_fields=["application_id"]
)

REQ["CreateLeadRequest"] = adapt_request_schema("CreateLeadSchema")
REQ["UpdateLeadStatusRequest"] = adapt_request_schema("UpdateLeadStatusSchema", strip_fields=["lead_id"])
REQ["AssignLeadRequest"] = adapt_request_schema("AssignLeadSchema", strip_fields=["lead_id"])
REQ["AddLeadCommentRequest"] = adapt_request_schema("AddLeadCommentSchema", strip_fields=["lead_id"])
REQ["AddLeadCreditInfoRequest"] = adapt_request_schema("AddLeadCreditInfoSchema", strip_fields=["lead_id"])
# Written out rather than adapted: UpdateLeadCreditInfoSchema post-dates docs/openapi.json.
REQ["UpdateLeadCreditInfoRequest"] = OBJ(
	{
		"loan_type": S(maxLength=140, nullable=True),
		"loan_amount": N(maximum=999999999999.0, minimum=0, exclusiveMinimum=True, nullable=True),
		"purpose_message": S(maxLength=2000, minLength=1, nullable=True),
		"loan_product": S(maxLength=140, minLength=1, nullable=True),
	},
	description="Send only the fields to change; at least one is required.",
)
REQ["ScheduleVisitRequest"] = adapt_request_schema("ScheduleVisitSchema")
REQ["UpdateVisitStatusRequest"] = adapt_request_schema(
	"UpdateVisitScheduleStatusSchema", strip_fields=["schedule_id"]
)

REQ["CreateLoanApplicationRequest"] = OBJ(
	{
		"lead_id": S(),
		"bank": S(),
	},
	required=["lead_id", "bank"],
	description="Converts a qualified lead into a bank-scoped loan application.",
)
REQ["UpdateBasicProfileRequest"] = adapt_request_schema("UpdateBasicProfileSchema", strip_fields=["lead_id"])
REQ["UpdateLoanStatusRequest"] = adapt_request_schema(
	"UpdateLoanStatusSchema", strip_fields=["application_id"]
)
REQ["UpdateLoanStatusRequest"]["properties"]["status"]["description"] = (
	"Stage id, stage label or archetype to move to. Forward only (A2C-605): a stage with a "
	"higher sequence in the bank's pipeline (stages may be skipped), or a Rejected stage from "
	"any stage that is not final. A lower or equal sequence returns 400 VALIDATION_ERROR "
	"\"Status cannot be moved back from '{current}' to '{target}'.\" and the current stage "
	"\"The application is already at '{target}'.\" A Completed or Rejected application cannot "
	"be changed (400). A refused change leaves the application unchanged and records no audit "
	"event."
)
REQ["UpdateLoanStepRequest"] = adapt_request_schema("UpdateLoanStepSchema", strip_fields=["application_id"])
REQ["AssignLoanOfficerRequest"] = adapt_request_schema(
	"AssignLoanOfficerSchema", strip_fields=["application_id"]
)
REQ["UploadSupportingDocumentsRequest"] = OBJ(
	{
		"files": ARR(
			OBJ(
				{"filename": S(), "filedata": S(description="Base64-encoded file content")},
				required=["filename", "filedata"],
			)
		),
	},
	required=["files"],
)

REQ["RequestOtpRequest"] = adapt_request_schema("RequestOTPSchema")
REQ["VerifyOtpRequest"] = adapt_request_schema("VerifyOTPSchema")
REQ["ResendOtpRequest"] = OBJ(
	{"lead_id": S(nullable=True), "consent_request": S()},
	required=["consent_request"],
)
# The OTP is the consent now; the signed PDF form is optional.
REQ["SubmitConsentRequest"] = adapt_request_schema("SubmitConsentSchema", new_required=["consent_request"])
REQ["ReceiveConsentDataRequest"] = adapt_request_schema("ReceiveConsentDataSchema")

_NOTIFICATION_IDS = {
	"ids": {
		"oneOf": [ARR(S()), S()],
		"description": "Notification ids, a list or comma-separated (at most 500). Send this or `all`.",
	},
	"all": B(default=False, description="true acts on all of the caller's notifications"),
}
REQ["UpdateNotificationRequest"] = OBJ(
	{"read": B(description="true marks read, false marks unread")}, required=["read"]
)
REQ["BulkUpdateNotificationsRequest"] = OBJ(
	{
		**copy.deepcopy(_NOTIFICATION_IDS),
		"read": B(default=True, description="true marks read, false marks unread"),
	}
)
REQ["BulkDeleteNotificationsRequest"] = OBJ(copy.deepcopy(_NOTIFICATION_IDS))

REQ["LeadInboundRequest"] = OBJ(
	{
		"phone_number": S(),
		"country_code": S(nullable=True),
		"external_id": S(nullable=True),
		"source": S(nullable=True, enum=["Missed Call", "IVR"]),
	},
	required=["phone_number"],
	description="Not documented with a request example; inferred from the endpoint's idempotency contract (dedupe by external_id, then by phone_number).",
	confidence="inferred",
)


# ---------------------------------------------------------------------------
# Query parameter sets, adapted the same way as request bodies.
# ---------------------------------------------------------------------------
def query_params_from_schema(original_name, descriptions=None, rename=None):
	descriptions = descriptions or {}
	rename = rename or {}
	src = ORIGINAL_SCHEMAS[original_name]
	params = []
	for pname, pdef in src.get("properties", {}).items():
		outname = rename.get(pname, pname)
		schema = clean_original(pdef)
		params.append(
			{
				"name": outname,
				"in": "query",
				"required": outname in src.get("required", []),
				"schema": schema,
				"description": descriptions.get(pname, ""),
			}
		)
	return params


PAGE_PARAMS = [
	{
		"name": "page",
		"in": "query",
		"required": False,
		"schema": I(minimum=1, default=1),
		"description": "Page number.",
	},
	{
		"name": "page_size",
		"in": "query",
		"required": False,
		"schema": I(minimum=1, maximum=100, default=20),
		"description": "Items per page.",
	},
]

QP = {}
QP["ListLoanApplications"] = query_params_from_schema(
	"GetAllLoansSchema", rename={"loan_amount": "loan_amount"}
)
QP["ListProducts"] = [
	{
		"name": "status",
		"in": "query",
		"required": False,
		"schema": S(nullable=True),
		"description": "Filter by status.",
	},
	{
		"name": "search",
		"in": "query",
		"required": False,
		"schema": S(nullable=True),
		"description": "Search product name.",
	},
	{
		"name": "category",
		"in": "query",
		"required": False,
		"schema": S(nullable=True),
		"description": "Filter by category id.",
	},
	{
		"name": "tag",
		"in": "query",
		"required": False,
		"schema": S(nullable=True),
		"description": "Filter by tag id.",
	},
	{
		"name": "min_interest_rate",
		"in": "query",
		"required": False,
		"schema": N(nullable=True),
		"description": "",
	},
	{
		"name": "max_interest_rate",
		"in": "query",
		"required": False,
		"schema": N(nullable=True),
		"description": "",
	},
	{"name": "min_amount", "in": "query", "required": False, "schema": N(nullable=True), "description": ""},
	{"name": "max_amount", "in": "query", "required": False, "schema": N(nullable=True), "description": ""},
	{
		"name": "tenure_months",
		"in": "query",
		"required": False,
		"schema": I(nullable=True),
		"description": "Exact tenure match.",
	},
	*PAGE_PARAMS,
]
QP["AdministrativeAreas"] = [
	{"name": n, "in": "query", "required": False, "schema": S(nullable=True), "description": d}
	for n, d in (
		("parent", "Parent area name, path_code or comma-separated list; omit for top-level regions."),
		("level_name", "Tier to return: Region, Zone, Woreda or Kebele."),
		("search", "Match on area name."),
		("ancestors_of", "Return the breadcrumb chain down to this area instead."),
		("limit", "Maximum rows (default 100, max 500)."),
	)
]
QP["CatalogList"] = query_params_from_schema("FarmerCatalogSchema")
QP["GetBankDetails"] = []  # bank id moves to path
QP["ListLeads"] = query_params_from_schema("GetLeadsSchema")
QP["ListVisitSchedules"] = query_params_from_schema("GetVisitSchedulesSchema")
QP["AssignableUsers"] = query_params_from_schema("GetAssignableUsersSchema")
QP["BasicProfile"] = [
	{
		"name": "include_consent_data",
		"in": "query",
		"required": False,
		"schema": I(nullable=True),
		"description": "Include consent request data (1 or 0)",
	}
]
QP["ListNotifications"] = [
	{
		"name": "status",
		"in": "query",
		"required": False,
		"schema": S(enum=["unread", "read", "all"], default="all"),
		"description": "Filter by read state. `unread_count` ignores it.",
	},
	*copy.deepcopy(PAGE_PARAMS),
]
QP["ConsentFarmerSearch"] = [
	{
		"name": "fayda_id",
		"in": "query",
		"required": True,
		"schema": S(),
		"description": "Fayda / national ID to search by.",
	}
]
QP["SupportingDocumentDownload"] = [
	{
		"name": "view",
		"in": "query",
		"required": False,
		"schema": I(nullable=True),
		"description": "1 to render inline; omit to download.",
	}
]
QP["DashboardChart"] = [
	{
		"name": "provider",
		"in": "query",
		"required": False,
		"schema": S(nullable=True),
		"description": "Participating bank id to narrow every figure to. Omit or `all` for the whole programme.",
	},
	{
		"name": "region",
		"in": "query",
		"required": False,
		"schema": S(nullable=True),
		"description": "Comma-separated region names, as the farmer registry reports them. Case-insensitive.",
	},
	{
		"name": "woreda",
		"in": "query",
		"required": False,
		"schema": S(nullable=True),
		"description": "Comma-separated woreda names. Case-insensitive.",
	},
]
QP["KycDocumentDownload"] = [
	{
		"name": "view",
		"in": "query",
		"required": False,
		"schema": I(nullable=True),
		"description": "1 to render inline; omit to download.",
	}
]
QP["GetBasicProfile"] = [
	{
		"name": "include_consent_data",
		"in": "query",
		"required": False,
		"schema": I(nullable=True),
		"description": "",
	}
]


# ---------------------------------------------------------------------------
# The 101 routes.
# ---------------------------------------------------------------------------
def R(
	method,
	path,
	summary,
	tag,
	security,
	request=None,
	query=None,
	response=None,
	paginated=False,
	path_params=None,
	legacy="",
	status=200,
	binary=False,
):
	return dict(
		method=method,
		path=path,
		summary=summary,
		tag=tag,
		security=security,
		request=request,
		query=query or [],
		response=response,
		paginated=paginated,
		path_params=path_params or [],
		legacy=legacy,
		status=status,
		binary=binary,
	)


ROUTES = [
	# --- 01 Identity & Access ---
	R(
		"post",
		"/v1/auth/register",
		"Register a new account",
		"Identity & Access",
		"public",
		"RegisterRequest",
		response="RegisterData",
		legacy="oan_auth_service.api.v1.auth.register_user",
	),
	R(
		"post",
		"/v1/auth/login",
		"Log in",
		"Identity & Access",
		"public",
		"LoginRequest",
		response="TokenPairData",
		legacy="oan_auth_service.api.v1.auth.login",
	),
	R(
		"post",
		"/v1/auth/refresh",
		"Refresh an access token",
		"Identity & Access",
		"public",
		"TokenRefreshRequest",
		response="TokenPairData",
		legacy="oan_auth_service.api.v1.auth.refresh",
	),
	R(
		"post",
		"/v1/auth/logout",
		"Log out",
		"Identity & Access",
		"public",
		"LogoutRequest",
		response="LogoutData",
		legacy="oan_auth_service.api.v1.auth.logout",
	),
	R(
		"post",
		"/v1/auth/password/forgot",
		"Request a password-recovery code",
		"Identity & Access",
		"public",
		"ForgotPasswordRequest",
		response="MessageData",
		legacy="oan_auth_service.api.v1.auth.forgot_password",
	),
	R(
		"post",
		"/v1/auth/password/reset",
		"Reset password with a recovery code",
		"Identity & Access",
		"public",
		"ResetPasswordRequest",
		response="MessageData",
		legacy="oan_auth_service.api.v1.auth.reset_password",
	),
	R(
		"post",
		"/v1/auth/password/initial",
		"Set initial password (invited users)",
		"Identity & Access",
		"public",
		"InitialPasswordRequest",
		response="MessageData",
		legacy="oan_auth_service.api.v1.auth.set_initial_password",
	),
	R(
		"get",
		"/v1/auth/iam/providers",
		"List login options",
		"Identity & Access",
		"public",
		response="IAMProvidersData",
		legacy="oan_auth_service.api.v1.auth.get_iam_providers",
	),
	R(
		"post",
		"/v1/auth/iam/login",
		"Start a login option",
		"Identity & Access",
		"public",
		"IAMLoginRequest",
		response="IAMLoginData",
		legacy="oan_auth_service.api.v1.auth.iam_login",
	),
	R(
		"patch",
		"/v1/me/password",
		"Change the current user's password",
		"Identity & Access",
		"bearer",
		"ChangePasswordRequest",
		response="MessageData",
		legacy="oan_a2c.api.auth.change_password",
	),
	R(
		"get",
		"/v1/auth/me",
		"Get the current user's identity",
		"Identity & Access",
		"bearer",
		response="UserMeData",
		legacy="oan_auth_service.api.v1.auth.get_me",
	),
	R(
		"get",
		"/v1/me/profile",
		"Get the current user's full profile",
		"Identity & Access",
		"bearer",
		response="ProfileData",
		legacy="oan_a2c.api.auth.get_user_profile",
	),
	R(
		"patch",
		"/v1/me/profile",
		"Update the current user's profile",
		"Identity & Access",
		"bearer",
		"UpdateProfileRequest",
		response="MessageData",
		legacy="oan_a2c.api.auth.update_profile",
	),
	# --- 02 Bank Onboarding & Administration ---
	R(
		"post",
		"/v1/banks",
		"Register a new bank",
		"Bank Onboarding & Administration",
		"bearer",
		"RegisterBankRequest",
		response="BankRegisteredData",
		legacy="oan_a2c.api.v1.seller.onboarding.register_bank",
	),
	R(
		"get",
		"/v1/banks/me",
		"Get the caller's bank profile",
		"Bank Onboarding & Administration",
		"bearer",
		response="BankProfileData",
		legacy="oan_a2c.api.v1.seller.onboarding.get_bank_profile",
	),
	R(
		"patch",
		"/v1/banks/me",
		"Update the caller's bank profile",
		"Bank Onboarding & Administration",
		"bearer",
		"UpdateBankProfileRequest",
		response="MessageData",
		legacy="oan_a2c.api.v1.seller.onboarding.update_bank_profile",
	),
	R(
		"patch",
		"/v1/banks/me/status",
		"Update the bank's onboarding status",
		"Bank Onboarding & Administration",
		"bearer",
		"UpdateBankStatusRequest",
		response="MessageData",
		legacy="oan_a2c.api.v1.seller.onboarding.update_bank_status",
	),
	R(
		"post",
		"/v1/banks/me/kyc-documents",
		"Upload the bank's KYC document",
		"Bank Onboarding & Administration",
		"bearer",
		"UploadKycRequest",
		response="FileUploadData",
		legacy="oan_a2c.api.v1.seller.onboarding.upload_kyc_document",
	),
	R(
		"get",
		"/v1/banks/me/kyc-documents",
		"Download the bank's KYC document",
		"Bank Onboarding & Administration",
		"bearer",
		query="KycDocumentDownload",
		legacy="oan_a2c.api.v1.seller.onboarding.download_kyc_document",
		binary=True,
	),
	R(
		"post",
		"/v1/images",
		"Upload an image (bank logo or user avatar)",
		"Bank Onboarding & Administration",
		"bearer",
		"UploadImageRequest",
		response="FileUploadData",
		legacy="oan_a2c.api.v1.seller.onboarding.upload_image",
	),
	R(
		"put",
		"/v1/banks/me/contacts",
		"Set GRO/OPS compliance contacts",
		"Bank Onboarding & Administration",
		"bearer",
		"SaveOrgContactsRequest",
		response="MessageData",
		legacy="oan_a2c.api.v1.seller.onboarding.save_org_contacts",
	),
	R(
		"get",
		"/v1/banks/me/team",
		"List the bank's team members",
		"Bank Onboarding & Administration",
		"bearer",
		response="TeamListData",
		legacy="oan_a2c.api.v1.seller.onboarding.list_users",
	),
	R(
		"post",
		"/v1/banks/me/team",
		"Invite a team member",
		"Bank Onboarding & Administration",
		"bearer",
		"InviteTeamMemberRequest",
		response="MessageData",
		legacy="oan_a2c.api.v1.seller.onboarding.invite_team_member",
	),
	R(
		"patch",
		"/v1/banks/me/team/{userId}",
		"Update a team member",
		"Bank Onboarding & Administration",
		"bearer",
		"UpdateTeamMemberRequest",
		response="MessageData",
		path_params=[("userId", "Team member's email address")],
		legacy="oan_a2c.api.v1.seller.onboarding.update_user",
	),
	R(
		"post",
		"/v1/banks/me/team/{userId}/password-reset",
		"Reset a team member's password",
		"Bank Onboarding & Administration",
		"bearer",
		"ResetMemberPasswordRequest",
		response="MessageData",
		path_params=[("userId", "Team member's email address")],
		legacy="oan_a2c.api.v1.seller.onboarding.reset_member_password",
	),
	R(
		"get",
		"/v1/banks/me/dashboard/stats",
		"Get the bank's dashboard metrics",
		"Bank Onboarding & Administration",
		"bearer",
		response="DashboardStatsData",
		legacy="oan_a2c.api.v1.seller.dashboard.get_stats",
	),
	# --- 03 Bank Cataloging ---
	R(
		"post",
		"/v1/banks/me/products",
		"Create one or more loan products",
		"Bank Cataloging",
		"bearer",
		"CreateProductRequest",
		response="ProductCreateData",
		legacy="oan_a2c.api.v1.seller.loan_products.create_product",
	),
	R(
		"get",
		"/v1/banks/me/products",
		"List the bank's loan products",
		"Bank Cataloging",
		"bearer",
		query="ListProducts",
		response="ProductListData",
		paginated=True,
		legacy="oan_a2c.api.v1.seller.loan_products.list_products",
	),
	R(
		"get",
		"/v1/banks/me/products/{id}",
		"Get a loan product",
		"Bank Cataloging",
		"bearer",
		response="ProductDetailData",
		path_params=[("id", "Product document id")],
		legacy="oan_a2c.api.v1.seller.loan_products.get_product",
	),
	R(
		"patch",
		"/v1/banks/me/products/{id}",
		"Update a loan product",
		"Bank Cataloging",
		"bearer",
		"UpdateProductRequest",
		response="MessageData",
		path_params=[("id", "Product document id")],
		legacy="oan_a2c.api.v1.seller.loan_products.update_product",
	),
	R(
		"patch",
		"/v1/banks/me/products/{id}/status",
		"Transition a product's status",
		"Bank Cataloging",
		"bearer",
		"SetProductStatusRequest",
		response="ProductMutationData",
		path_params=[("id", "Product document id")],
		legacy="oan_a2c.api.v1.seller.loan_products.set_product_status",
	),
	R(
		"get",
		"/v1/banks/me/products/{id}/audit-log",
		"Get a product's status-change history",
		"Bank Cataloging",
		"bearer",
		response="ProductAuditData",
		path_params=[("id", "Product document id")],
		legacy="oan_a2c.api.v1.seller.loan_products.get_product_comment",
	),
	R(
		"put",
		"/v1/banks/me/products/{id}/categories",
		"Set a product's categories",
		"Bank Cataloging",
		"bearer",
		"SetProductCategoriesRequest",
		response="MessageData",
		path_params=[("id", "Product document id")],
		legacy="oan_a2c.api.v1.seller.taxonomy.set_product_categories",
	),
	R(
		"put",
		"/v1/banks/me/products/{id}/tags",
		"Set a product's tags",
		"Bank Cataloging",
		"bearer",
		"SetProductTagsRequest",
		response="MessageData",
		path_params=[("id", "Product document id")],
		legacy="oan_a2c.api.v1.seller.taxonomy.set_product_tags",
	),
	R(
		"put",
		"/v1/banks/me/products/{id}/attributes",
		"Set a product's attributes",
		"Bank Cataloging",
		"bearer",
		"SetProductAttributesRequest",
		response="MessageData",
		path_params=[("id", "Product document id")],
		legacy="oan_a2c.api.v1.seller.taxonomy.set_product_attributes",
	),
	R(
		"get",
		"/v1/administrative-areas",
		"List administrative areas",
		"Bank Cataloging",
		"public",
		query="AdministrativeAreas",
		response="AdministrativeAreaListData",
		legacy="oan_a2c.api.v1.administrative_areas.get_areas",
	),
	R(
		"get",
		"/v1/taxonomy/categories",
		"List marketplace categories",
		"Bank Cataloging",
		"bearer",
		response="CategoryListData",
		legacy="oan_a2c.api.v1.seller.taxonomy.get_categories",
	),
	R(
		"get",
		"/v1/taxonomy/tags",
		"List marketplace tags",
		"Bank Cataloging",
		"bearer",
		response="TagListData",
		legacy="oan_a2c.api.v1.seller.taxonomy.get_tags",
	),
	R(
		"get",
		"/v1/taxonomy/attributes",
		"List marketplace attributes",
		"Bank Cataloging",
		"bearer",
		response="AttributeListData",
		legacy="oan_a2c.api.v1.seller.taxonomy.get_attributes",
	),
	R(
		"post",
		"/v1/admin/taxonomy/categories",
		"Create a marketplace category",
		"Bank Cataloging",
		"bearer",
		"CreateCategoryRequest",
		response="TermCreatedData",
		legacy="oan_a2c.api.v1.seller.taxonomy.create_category",
	),
	R(
		"post",
		"/v1/admin/taxonomy/tags",
		"Create a marketplace tag",
		"Bank Cataloging",
		"bearer",
		"CreateTagRequest",
		response="TermCreatedData",
		legacy="oan_a2c.api.v1.seller.taxonomy.create_tag",
	),
	R(
		"post",
		"/v1/admin/taxonomy/attribute-terms",
		"Create a product attribute term",
		"Bank Cataloging",
		"bearer",
		"CreateAttributeTermRequest",
		response="TermCreatedData",
		legacy="oan_a2c.api.v1.seller.taxonomy.create_attribute_term",
	),
	R(
		"get",
		"/v1/banks/me/pipeline-stages",
		"List the bank's pipeline stages",
		"Bank Cataloging",
		"bearer",
		response="PipelineStageListData",
		legacy="oan_a2c.api.v1.seller.loan_stages.get_stages",
	),
	R(
		"post",
		"/v1/banks/me/pipeline-stages",
		"Add a pipeline stage",
		"Bank Cataloging",
		"bearer",
		"AddPipelineStageRequest",
		response="PipelineStageCreateData",
		legacy="oan_a2c.api.v1.seller.loan_stages.add_stage",
	),
	R(
		"put",
		"/v1/banks/me/pipeline-stages",
		"Reorder or replace the pipeline",
		"Bank Cataloging",
		"bearer",
		"SyncPipelineStagesRequest",
		response="PipelineStageListData",
		legacy="oan_a2c.api.v1.seller.loan_stages.sync_stages",
	),
	# --- 04 Catalog Discovery ---
	R(
		"get",
		"/v1/catalog/products",
		"Browse the marketplace catalog",
		"Catalog Discovery",
		"bearer",
		query="CatalogList",
		response="CatalogListData",
		paginated=True,
		legacy="oan_a2c.api.v1.farmer.catalog.list_catalog",
	),
	R(
		"get",
		"/v1/catalog/banks/{bankId}",
		"Get a bank's storefront detail",
		"Catalog Discovery",
		"bearer",
		response="BankStorefrontData",
		path_params=[("bankId", "Bank document id")],
		legacy="oan_a2c.api.v1.farmer.catalog.get_bank_details",
	),
	R(
		"get",
		"/v1/catalog/facets",
		"Get catalog filter options",
		"Catalog Discovery",
		"bearer",
		response="CatalogFacetsData",
		legacy="oan_a2c.api.v1.farmer.catalog.get_catalog_facets",
	),
	R(
		"get",
		"/v1/catalog/saved-products",
		"List the caller's saved products",
		"Catalog Discovery",
		"bearer",
		response="SavedProductsData",
		legacy="oan_a2c.api.v1.farmer.catalog.get_saved_products",
	),
	R(
		"put",
		"/v1/catalog/saved-products/{productId}",
		"Save a product",
		"Catalog Discovery",
		"bearer",
		response="MessageData",
		path_params=[("productId", "Product document id")],
		legacy="oan_a2c.api.v1.farmer.catalog.save_product",
	),
	R(
		"delete",
		"/v1/catalog/saved-products/{productId}",
		"Remove a saved product",
		"Catalog Discovery",
		"bearer",
		response="MessageData",
		path_params=[("productId", "Product document id")],
		legacy="oan_a2c.api.v1.farmer.catalog.unsave_product",
	),
	R(
		"get",
		"/v1/me/dashboard",
		"Get the farmer's dashboard summary",
		"Catalog Discovery",
		"bearer",
		response="FarmerDashboardData",
		legacy="oan_a2c.api.v1.farmer.dashboard.get_dashboard_summary",
	),
	# --- 05 Applications (Farmer Self-Service) ---
	R(
		"post",
		"/v1/applications",
		"Create a draft application",
		"Applications (Farmer Self-Service)",
		"bearer",
		"CreateApplicationRequest",
		response="FarmerApplicationCreatedData",
		legacy="oan_a2c.api.v1.farmer.applications.create_application",
	),
	R(
		"get",
		"/v1/applications",
		"List the farmer's applications",
		"Applications (Farmer Self-Service)",
		"bearer",
		response="FarmerApplicationListData",
		legacy="oan_a2c.api.v1.farmer.applications.list_applications",
	),
	R(
		"get",
		"/v1/applications/{id}",
		"Get an application",
		"Applications (Farmer Self-Service)",
		"bearer",
		response="FarmerApplicationData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.farmer.applications.get_application",
	),
	R(
		"patch",
		"/v1/applications/{id}",
		"Update a draft application",
		"Applications (Farmer Self-Service)",
		"bearer",
		"UpdateApplicationRequest",
		response="MessageData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.farmer.applications.update_application",
	),
	R(
		"post",
		"/v1/applications/{id}/submit",
		"Submit an application to the bank",
		"Applications (Farmer Self-Service)",
		"bearer",
		response="MessageData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.farmer.applications.submit_application",
	),
	# --- 06 CRM Leads & Field Ops ---
	R(
		"post",
		"/v1/leads",
		"Create a lead",
		"CRM - Leads & Field Ops",
		"bearer",
		"CreateLeadRequest",
		response="MessageData",
		legacy="oan_a2c.api.v1.leads.create_lead",
	),
	R(
		"get",
		"/v1/leads",
		"List and search leads",
		"CRM - Leads & Field Ops",
		"bearer",
		query="ListLeads",
		response="LeadListData",
		paginated=True,
		legacy="oan_a2c.api.v1.leads.get_leads",
	),
	R(
		"get",
		"/v1/leads/summary",
		"Get lead counts by status",
		"CRM - Leads & Field Ops",
		"bearer",
		response="LeadSummaryData",
		legacy="oan_a2c.api.v1.leads.get_lead_summary",
	),
	R(
		"get",
		"/v1/leads/metadata",
		"Get lead form dropdown options",
		"CRM - Leads & Field Ops",
		"bearer",
		response="LeadMetadataData",
		legacy="oan_a2c.api.v1.leads.get_lead_metadata",
	),
	R(
		"get",
		"/v1/leads/assignable-users",
		"List assignable agents",
		"CRM - Leads & Field Ops",
		"bearer",
		query="AssignableUsers",
		response="AssignableUsersData",
		legacy="oan_a2c.api.v1.leads.get_assignable_users",
	),
	R(
		"patch",
		"/v1/leads/{id}/status",
		"Update a lead's status",
		"CRM - Leads & Field Ops",
		"bearer",
		"UpdateLeadStatusRequest",
		response="MessageData",
		path_params=[("id", "Lead document id")],
		legacy="oan_a2c.api.v1.leads.update_lead_status",
	),
	R(
		"patch",
		"/v1/leads/{id}/assignment",
		"Assign a lead to an agent",
		"CRM - Leads & Field Ops",
		"bearer",
		"AssignLeadRequest",
		response="MessageData",
		path_params=[("id", "Lead document id")],
		legacy="oan_a2c.api.v1.leads.assign_lead",
	),
	R(
		"post",
		"/v1/leads/{id}/comments",
		"Add a comment to a lead",
		"CRM - Leads & Field Ops",
		"bearer",
		"AddLeadCommentRequest",
		response="LeadCommentData",
		path_params=[("id", "Lead document id")],
		legacy="oan_a2c.api.v1.leads.add_lead_comment",
	),
	R(
		"get",
		"/v1/leads/{id}/timeline",
		"Get a lead's activity timeline",
		"CRM - Leads & Field Ops",
		"bearer",
		response="LeadTimelineData",
		path_params=[("id", "Lead document id")],
		legacy="oan_a2c.api.v1.leads.get_lead_timeline",
	),
	R(
		"get",
		"/v1/leads/{id}/call-logs",
		"Get a lead's call history",
		"CRM - Leads & Field Ops",
		"bearer",
		response="LeadCallLogsData",
		path_params=[("id", "Lead document id")],
		legacy="oan_a2c.api.v1.leads.get_lead_call_logs",
	),
	R(
		"get",
		"/v1/leads/{id}/credit-info",
		"List credit information for a lead",
		"CRM - Leads & Field Ops",
		"bearer",
		response="LeadCreditInfoListData",
		path_params=[("id", "Lead document id")],
		legacy="oan_a2c.api.v1.leads.get_lead_credit_infos",
	),
	R(
		"post",
		"/v1/leads/{id}/credit-info",
		"Add credit information for a lead",
		"CRM - Leads & Field Ops",
		"bearer",
		"AddLeadCreditInfoRequest",
		response="LeadCreditInfoCreatedData",
		path_params=[("id", "Lead document id")],
		legacy="oan_a2c.api.v1.leads.add_lead_credit_info",
	),
	R(
		"patch",
		"/v1/leads/{id}/credit-info/{credit_info_id}",
		"Edit a lead's credit information",
		"CRM - Leads & Field Ops",
		"bearer",
		"UpdateLeadCreditInfoRequest",
		response="LeadCreditInfoCreatedData",
		path_params=[("id", "Lead document id"), ("credit_info_id", "Credit Information document id")],
		legacy="oan_a2c.api.v1.leads.update_lead_credit_info",
	),
	R(
		"get",
		"/v1/visit-schedules",
		"List scheduled visits",
		"CRM - Leads & Field Ops",
		"bearer",
		query="ListVisitSchedules",
		response="VisitScheduleListData",
		paginated=True,
		legacy="oan_a2c.api.v1.leads.get_visit_schedules",
	),
	R(
		"post",
		"/v1/visit-schedules",
		"Schedule a field visit",
		"CRM - Leads & Field Ops",
		"bearer",
		"ScheduleVisitRequest",
		response="VisitScheduleCreatedData",
		legacy="oan_a2c.api.v1.leads.schedule_visit",
	),
	R(
		"patch",
		"/v1/visit-schedules/{id}/status",
		"Update a visit's status",
		"CRM - Leads & Field Ops",
		"bearer",
		"UpdateVisitStatusRequest",
		response="MessageData",
		path_params=[("id", "Visit schedule document id")],
		legacy="oan_a2c.api.v1.leads.update_visit_schedule_status",
	),
	# --- 07 Loan Underwriting ---
	R(
		"post",
		"/v1/loan-applications",
		"Convert a lead into a loan application",
		"Loan Underwriting",
		"bearer",
		"CreateLoanApplicationRequest",
		response="LoanApplicationCreatedData",
		legacy="oan_a2c.api.v1.loan_applications.create_loan_application",
	),
	R(
		"get",
		"/v1/loan-applications",
		"List loan applications",
		"Loan Underwriting",
		"bearer",
		query="ListLoanApplications",
		response="LoanApplicationListData",
		paginated=True,
		legacy="oan_a2c.api.v1.loan_applications.get_all_loans",
	),
	R(
		"get",
		"/v1/loan-applications/summary",
		"Get loan totals by pipeline status",
		"Loan Underwriting",
		"bearer",
		response="LoanSummaryData",
		legacy="oan_a2c.api.v1.loan_applications.get_loan_summary",
	),
	R(
		"get",
		"/v1/loan-applications/metadata",
		"Get loan status dropdown options",
		"Loan Underwriting",
		"bearer",
		response="LoanMetadataData",
		legacy="oan_a2c.api.v1.loan_applications.get_loan_metadata",
	),
	R(
		"get",
		"/v1/loan-applications/{id}/full-profile",
		"Get the full underwriting profile",
		"Loan Underwriting",
		"bearer",
		response="LoanApplicationFullProfileData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.get_full_profile",
	),
	R(
		"get",
		"/v1/loan-applications/basic-profile",
		"Get the basic profile",
		"Loan Underwriting",
		"bearer",
		query="BasicProfile",
		response="LoanApplicationBasicProfileData",
		legacy="oan_a2c.api.v1.loan_applications.get_basic_profile",
	),
	R(
		"patch",
		"/v1/loan-applications/basic-profile",
		"Update the basic profile",
		"Loan Underwriting",
		"bearer",
		"UpdateBasicProfileRequest",
		response="MessageData",
		legacy="oan_a2c.api.v1.loan_applications.update_basic_profile",
	),
	R(
		"get",
		"/v1/loan-applications/{id}/basic-profile",
		"Get the applicant's basic profile",
		"Loan Underwriting",
		"bearer",
		response="LoanApplicationBasicProfileData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.get_basic_profile",
	),
	R(
		"patch",
		"/v1/loan-applications/{id}/basic-profile",
		"Update the applicant's basic profile",
		"Loan Underwriting",
		"bearer",
		"UpdateBasicProfileRequest",
		response="MessageData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.update_basic_profile",
	),
	R(
		"patch",
		"/v1/loan-applications/{id}/status",
		"Move an application to a new pipeline stage",
		"Loan Underwriting",
		"bearer",
		"UpdateLoanStatusRequest",
		response="MessageData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.update_loan_status",
	),
	R(
		"patch",
		"/v1/loan-applications/{id}/step",
		"Advance an application's processing step",
		"Loan Underwriting",
		"bearer",
		"UpdateLoanStepRequest",
		response="MessageData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.update_loan_step",
	),
	R(
		"patch",
		"/v1/loan-applications/{id}/officer",
		"Assign a loan officer",
		"Loan Underwriting",
		"bearer",
		"AssignLoanOfficerRequest",
		response="MessageData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.assign_loan_officer",
	),
	R(
		"get",
		"/v1/loan-applications/{id}/documents",
		"List supporting documents",
		"Loan Underwriting",
		"bearer",
		response="SupportingDocumentListData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.get_supporting_documents",
	),
	R(
		"post",
		"/v1/loan-applications/{id}/documents",
		"Upload a supporting document",
		"Loan Underwriting",
		"bearer",
		"UploadSupportingDocumentsRequest",
		response="SupportingDocumentUploadData",
		path_params=[("id", "Application document id")],
		legacy="oan_a2c.api.v1.loan_applications.upload_supporting_documents",
	),
	R(
		"get",
		"/v1/loan-applications/{id}/documents/{docId}/content",
		"Download a supporting document",
		"Loan Underwriting",
		"bearer",
		path_params=[("id", "Application document id"), ("docId", "Document file id")],
		legacy="oan_a2c.api.v1.loan_applications.download_supporting_document",
		binary=True,
	),
	R(
		"delete",
		"/v1/loan-applications/{id}/documents/{docId}",
		"Delete a supporting document",
		"Loan Underwriting",
		"bearer",
		response="MessageData",
		path_params=[("id", "Application document id"), ("docId", "Document file id")],
		legacy="oan_a2c.api.v1.loan_applications.delete_supporting_document",
	),
	# --- 08 Consent Management ---
	R(
		"get",
		"/v1/consent/farmers",
		"Search for a farmer by national ID",
		"Consent Management",
		"bearer",
		query="ConsentFarmerSearch",
		response="FarmerSearchData",
		legacy="oan_a2c.api.v1.consent.consent.search_farmer",
	),
	R(
		"get",
		"/v1/consent/reasons",
		"List approved consent reasons",
		"Consent Management",
		"bearer",
		response="ConsentReasonListData",
		legacy="oan_a2c.api.v1.consent.consent.get_consent_reasons",
	),
	R(
		"get",
		"/v1/consent/allowed-fields",
		"List the partner's allowed data fields",
		"Consent Management",
		"bearer",
		response="AllowedFieldListData",
		legacy="oan_a2c.api.v1.consent.consent.get_consent_allowed_fields",
	),
	R(
		"get",
		"/v1/consent/partners/me/allowed-field-ids",
		"Get allowed field ids",
		"Consent Management",
		"bearer",
		response="AllowedFieldListData",
		legacy="oan_a2c.api.v1.consent.consent.get_partner_allowed_data_field_ids",
	),
	R(
		"post",
		"/v1/consent/otp",
		"Request a verification code",
		"Consent Management",
		"bearer",
		"RequestOtpRequest",
		response="OtpRequestData",
		legacy="oan_a2c.api.v1.consent.consent.request_otp",
	),
	R(
		"post",
		"/v1/consent/otp/verify",
		"Verify a one-time code",
		"Consent Management",
		"bearer",
		"VerifyOtpRequest",
		response="OtpVerifyData",
		legacy="oan_a2c.api.v1.consent.consent.verify_otp",
	),
	R(
		"post",
		"/v1/consent/otp/resend",
		"Resend the one-time code",
		"Consent Management",
		"bearer",
		"ResendOtpRequest",
		response="OtpRequestData",
		legacy="oan_a2c.api.v1.consent.consent.resend_otp",
	),
	R(
		"post",
		"/v1/consent/requests",
		"Submit a signed consent request",
		"Consent Management",
		"bearer",
		"SubmitConsentRequest",
		response="ConsentSubmitData",
		legacy="oan_a2c.api.v1.consent.consent.submit_consent",
	),
	R(
		"post",
		"/v1/webhooks/consent-data",
		"Receive a consent decision",
		"Consent Management",
		"partner-key",
		"ReceiveConsentDataRequest",
		response="ConsentWebhookAckData",
		legacy="oan_a2c.api.v1.webhook_consent_data.receive_consent_data",
	),
	# --- 09 Notifications ---
	R(
		"get",
		"/v1/notifications",
		"List my notifications",
		"Notifications",
		"bearer",
		query="ListNotifications",
		response="NotificationListData",
		paginated=True,
		legacy="oan_auth_service.api.v1.notifications.list_notifications",
	),
	R(
		"patch",
		"/v1/notifications",
		"Mark many of my notifications read or unread",
		"Notifications",
		"bearer",
		"BulkUpdateNotificationsRequest",
		response="NotificationUpdateData",
		legacy="oan_auth_service.api.v1.notifications.bulk_update_notifications",
	),
	R(
		"delete",
		"/v1/notifications",
		"Delete many of my notifications",
		"Notifications",
		"bearer",
		"BulkDeleteNotificationsRequest",
		response="NotificationDeleteData",
		legacy="oan_auth_service.api.v1.notifications.bulk_delete_notifications",
	),
	R(
		"get",
		"/v1/notifications/{notification_id}",
		"Get one of my notifications",
		"Notifications",
		"bearer",
		response="NotificationItem",
		path_params=[("notification_id", "Notification Log id")],
		legacy="oan_auth_service.api.v1.notifications.get_notification",
	),
	R(
		"patch",
		"/v1/notifications/{notification_id}",
		"Mark one of my notifications read or unread",
		"Notifications",
		"bearer",
		"UpdateNotificationRequest",
		response="NotificationItem",
		path_params=[("notification_id", "Notification Log id")],
		legacy="oan_auth_service.api.v1.notifications.update_notification",
	),
	R(
		"delete",
		"/v1/notifications/{notification_id}",
		"Delete one of my notifications",
		"Notifications",
		"bearer",
		path_params=[("notification_id", "Notification Log id")],
		legacy="oan_auth_service.api.v1.notifications.delete_notification",
	),
	# --- 10 Inbound Webhooks ---
	R(
		"post",
		"/v1/webhooks/leads",
		"Receive a lead referral",
		"Inbound Webhooks",
		"partner-key",
		"LeadInboundRequest",
		response="LeadInboundData",
		legacy="oan_a2c.api.v1.webhooks.lead_inbound",
	),
	# --- 11 Programme Dashboards ---
	R(
		"get",
		"/v1/charts/{chart_id}",
		"Get aggregate data for a dashboard chart",
		"Programme Dashboards",
		"dashboard-key",
		query="DashboardChart",
		response="DashboardChartRows",
		path_params=[("chart_id", "Chart identifier, e.g. a2cKpis.")],
		legacy="oan_a2c.api.v1.dashboard.get_chart",
	),
]
assert len(ROUTES) == 105, f"expected 105 routes, got {len(ROUTES)}"

data(
	"ConsentReasonListData",
	OBJ(
		{"reasons": ARR(REF("ConsentReason"))},
		required=["reasons"],
		description="The source examples show `data` as a bare array of reasons; wrapped here in a named object for a cleaner generated client. See x-legacy-response-shape.",
	),
)
DATA_SCHEMAS["ConsentReasonListData"]["x-legacy-response-shape"] = (
	"data is a bare JSON array in the current backend, not {reasons: [...]}"
)
data("AllowedFieldListData", OBJ({"fields": ARR(REF("AllowedField"))}, required=["fields"]))
DATA_SCHEMAS["AllowedFieldListData"]["x-legacy-response-shape"] = (
	"data is a bare JSON array in the current backend, not {fields: [...]}"
)

# ---------------------------------------------------------------------------
# Assemble the OpenAPI document
# ---------------------------------------------------------------------------
TAGS = [
	{
		"name": "Identity & Access",
		"description": "Registration, login, token lifecycle, and the caller's own profile.",
	},
	{
		"name": "Bank Onboarding & Administration",
		"description": "Bank registration, KYC, organizational profile, and team management.",
	},
	{
		"name": "Bank Cataloging",
		"description": "Loan product authoring, marketplace taxonomy, and pipeline configuration.",
	},
	{"name": "Catalog Discovery", "description": "Farmer-facing marketplace browsing."},
	{
		"name": "Applications (Farmer Self-Service)",
		"description": "The farmer's own loan application draft and submission.",
	},
	{
		"name": "CRM - Leads & Field Ops",
		"description": "Lead capture, qualification, and field-visit scheduling (Development Agent).",
	},
	{
		"name": "Loan Underwriting",
		"description": "Bank-scoped loan application review and pipeline movement.",
	},
	{
		"name": "Consent Management",
		"description": "Fayda national ID consent capture and the inbound registry webhook.",
	},
	{"name": "Notifications", "description": "In-app notifications for the signed-in user."},
	{"name": "Inbound Webhooks", "description": "Server-to-server receivers for external systems."},
	{
		"name": "Programme Dashboards",
		"description": "Public, aggregate-only chart data for the OAN programme dashboards.",
	},
]


def response_object(route):
	if route["binary"]:
		return {
			"description": "The raw file content.",
			"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
		}
	envelope = {"allOf": [{"$ref": "#/components/schemas/StandardSuccessResponse"}]}
	if route["response"]:
		data_override = {
			"type": "object",
			"properties": {"data": {"$ref": f"#/components/schemas/{route['response']}"}},
		}
		if route["paginated"]:
			data_override["properties"]["pagination"] = {"$ref": "#/components/schemas/Pagination"}
		envelope["allOf"].append(data_override)
	return {"description": "Successful operation.", "content": {"application/json": {"schema": envelope}}}


ERROR_REFS = {
	"400": {"$ref": "#/components/responses/400ValidationError"},
	"401": {"$ref": "#/components/responses/401Unauthorized"},
	"403": {"$ref": "#/components/responses/403Forbidden"},
	"404": {"$ref": "#/components/responses/404NotFound"},
	"429": {"$ref": "#/components/responses/429RateLimited"},
	"500": {"$ref": "#/components/responses/500InternalError"},
}

paths = {}
for r in ROUTES:
	params = []
	for pname, pdesc in r["path_params"]:
		params.append(
			{
				"name": pname,
				"in": "path",
				"required": True,
				"schema": {"type": "string"},
				"description": pdesc,
			}
		)
	if r["query"]:
		params.extend(QP[r["query"]])

	op = {
		"summary": r["summary"],
		"tags": [r["tag"]],
		"operationId": r["method"]
		+ "_"
		+ r["path"].strip("/").replace("/", "_").replace("{", "").replace("}", ""),
		"x-legacy-rpc-method": r["legacy"],
		"parameters": params or None,
		"responses": {str(r["status"]): response_object(r), **ERROR_REFS},
	}
	if op["parameters"] is None:
		del op["parameters"]

	if r["security"] == "public":
		op["security"] = []
	elif r["security"] == "partner-key":
		op["security"] = [{"PartnerApiKeyAuth": []}]
	elif r["security"] == "dashboard-key":
		op["security"] = [{"DashboardKeyAuth": []}]
	else:
		op["security"] = [{"BearerAuth": []}]

	if r["request"]:
		op["requestBody"] = {
			"required": True,
			"content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{r['request']}"}}},
		}

	paths.setdefault(r["path"], {})[r["method"]] = op

components_schemas = {
	"StandardSuccessResponse": OBJ(
		{
			"status": S(example="success"),
			"message": S(example="Success"),
			"data": OBJ(
				{}, description="Overridden per-operation via allOf; see the operation's response schema."
			),
			"meta": OBJ({}, description="Auxiliary metadata."),
			"pagination": REF("Pagination"),
			"request_id": S(format="uuid"),
		},
		required=["status", "message"],
	),
	"StandardErrorResponse": OBJ(
		{
			"status": S(example="error"),
			"message": S(example="Validation failed"),
			"code": S(
				enum=[
					"VALIDATION_ERROR",
					"AUTHENTICATION_ERROR",
					"PERMISSION_DENIED",
					"BANK_NOT_ACTIVE",
					"BANK_NOT_ONBOARDED",
					"NOT_OWN_FAYDA_ID",
					"PASSWORD_CHANGE_REQUIRED",
					"NOT_FOUND",
					"RATE_LIMITED",
					"INTERNAL_ERROR",
					"GENERIC_ERROR",
				]
			),
			"details": OBJ({}, description="Field-level validation errors or context."),
			"request_id": S(format="uuid"),
		},
		required=["status", "message", "code"],
	),
	"Pagination": OBJ(
		{
			"page": I(example=1),
			"page_size": I(example=20),
			"total": I(example=100),
			"total_pages": I(example=5),
			"has_next": B(example=True),
		},
		description="Present on paginated list responses; null otherwise.",
	),
}
components_schemas.update(REQ)
components_schemas.update(DATA_SCHEMAS)
components_schemas.update(SUBSCHEMAS)

components_responses = {
	"400ValidationError": {
		"description": "Request failed validation.",
		"content": {"application/json": {"schema": REF("StandardErrorResponse")}},
	},
	"401Unauthorized": {
		"description": "Missing or invalid credential.",
		"content": {"application/json": {"schema": REF("StandardErrorResponse")}},
	},
	"403Forbidden": {
		"description": "Access denied, insufficient permissions, or bank not active.",
		"content": {"application/json": {"schema": REF("StandardErrorResponse")}},
	},
	"404NotFound": {
		"description": "Resource not found.",
		"content": {"application/json": {"schema": REF("StandardErrorResponse")}},
	},
	"429RateLimited": {
		"description": "Rate limit exceeded.",
		"content": {"application/json": {"schema": REF("StandardErrorResponse")}},
	},
	"500InternalError": {
		"description": "Unexpected server error.",
		"content": {"application/json": {"schema": REF("StandardErrorResponse")}},
	},
}

doc = {
	"openapi": "3.0.3",
	"info": {
		"title": "OpenAgriNet Access to Credit (A2C) API",
		"version": "1.0.0",
		"description": (
			"REST API for the OpenAgriNet Access to Credit platform, covering bank onboarding, loan "
			"product cataloging, the farmer-facing marketplace, loan underwriting, Fayda national ID "
			"consent capture, and platform notifications.\n\n"
			"This document supersedes the team's original RPC-bridge specification "
			"(`POST /api/method/<dotted.path>` for every operation). Routes, verbs, and per-operation "
			"response schemas here reflect the REST facade design in `A2C_API_REST_Routing_Map.md`; "
			"the legacy method each operation maps to is preserved in the `x-legacy-rpc-method` "
			"extension on every operation for backend traceability during implementation.\n\n"
			"Response schemas are typed per operation. Where no documented example response existed "
			"in the source workflow guides, the schema is marked `x-schema-confidence: inferred` and "
			"should be confirmed against the live implementation before being treated as binding."
		),
		"contact": {"name": "OpenAgriNet Support", "email": "admin@openagrinet.org"},
		"license": {"name": "Apache 2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0.html"},
	},
	"servers": [
		{"url": "https://api.a2c.openagrinet.org", "description": "Production"},
		{"url": "https://api.staging.a2c.openagrinet.org", "description": "Staging"},
	],
	"tags": TAGS,
	"security": [{"BearerAuth": []}],
	"paths": paths,
	"components": {
		"securitySchemes": {
			"BearerAuth": {
				"type": "http",
				"scheme": "bearer",
				"bearerFormat": "JWT",
				"description": "JWT access token issued by /v1/auth/login. The gateway validates signature and expiry only; role and bank-scope authorization are enforced by the platform.",
			},
			"PartnerApiKeyAuth": {
				"type": "apiKey",
				"in": "header",
				"name": "Authorization",
				"description": "Format: `token <api_key>:<api_secret>`. Used only by the two inbound webhook receivers; issued per partner and paired with IP allowlisting at the gateway.",
			},
			"DashboardKeyAuth": {
				"type": "apiKey",
				"in": "header",
				"name": "apikey",
				"description": "API key of the OAN dashboards (gateway consumer `a2c-oan-dashboards`). Checked and stripped by the gateway; the platform itself treats the route as public, so today, before the gateway enforces keys, the header is simply ignored.",
			},
		},
		"schemas": components_schemas,
		"responses": components_responses,
	},
}

_write_specs(doc)
