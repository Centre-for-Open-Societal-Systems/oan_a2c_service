#!/usr/bin/env python3
"""Writes openapi_v1.yaml (internal: Frappe paths) and openapi_v1.public.yaml (the contract,
`/v1/...` behind the gateway) from the routes the app declares.

Which operations exist comes from `@route`, with its gateway tier, using the generator shared by
the OAN Frappe services (`oan_auth_service.openapi_generator`). `catalog.yaml` adds the detail the
code does not declare. Do not edit the two generated files by hand.

Run from the bench's `sites` folder, in a bench that has oan_auth_service and this app:

    ../env/bin/python ../apps/oan_a2c/openapi/generate_openapi_spec.py

then run apisix/generate_apisix_config_from_spec.py. CI runs both and fails when the committed
files differ from what the code declares.
"""

import copy
import importlib
import re
from pathlib import Path
from typing import Any

import frappe
import yaml
from oan_auth_service.openapi_generator import api_doc_of, build_openapi, write_specs
from pypika import Table

HERE = Path(__file__).resolve().parent
TITLE = "A2C API"
REF_PREFIX = "#/components/"
# What a Pydantic constraint says that the catalog may not: added only where the catalog is silent.
LIMIT_KEYS = ("minLength", "maxLength", "minimum", "maximum", "pattern", "format", "enum")


def import_routes() -> None:
	"""Import every endpoint module; a failure raises, so no route is silently left out."""
	# A module builds queries at import time, which needs no site, only this.
	frappe.local.qb = type("_QB", (), {"DocType": staticmethod(lambda name: Table(f"tab{name}"))})()
	from oan_a2c.api.router import _ROUTE_MODULES

	for module in _ROUTE_MODULES:
		importlib.import_module(module)


def merge_request_schema(catalog: dict[str, Any], generated: dict[str, Any]) -> None:
	"""Add to the catalog's request schema what the Pydantic model says and it does not.

	A validator can require a field or limit its text without the schema showing it, so what the
	catalog says stays.
	"""
	for name, definition in (generated.get("properties") or {}).items():
		properties = catalog.setdefault("properties", {})
		if name not in properties:
			properties[name] = definition
			continue
		for key in ("description", *LIMIT_KEYS):
			if key in definition and key not in properties[name]:
				properties[name][key] = definition[key]
	required = list(dict.fromkeys([*catalog.get("required", []), *generated.get("required", [])]))
	if required:
		catalog["required"] = required


def description_of(dotted: str) -> str | None:
	"""The `@api_doc(description=...)` of an endpoint. Docstrings are internal notes, not contract."""
	module, _, name = dotted.rpartition(".")
	return (api_doc_of(getattr(importlib.import_module(module), name)) or {}).get("description")


def apply_entry(op: dict[str, Any], entry: dict[str, Any], schemas: dict[str, Any]) -> None:
	"""Lay one catalog entry over the operation built from the code."""
	for key in ("operationId", "responses"):
		if key in entry:
			op[key] = entry[key]
	if not op["tags"]:
		op["tags"] = entry.get("tags", [])
	if entry.get("description") and "description" not in op:
		op["description"] = entry["description"]
	if "security" in entry:
		op["security"] = entry["security"]
	else:
		op.pop("security", None)  # the document's default applies

	known = {(p["name"], p["in"]) for p in entry.get("parameters", [])}
	added = [p for p in op.get("parameters", []) if (p["name"], p["in"]) not in known and p["in"] != "path"]
	paths = [p for p in op.get("parameters", []) if p["in"] == "path" and (p["name"], "path") not in known]
	if parameters := [*paths, *entry.get("parameters", []), *added]:
		op["parameters"] = parameters

	if "requestBody" in entry:
		ref = entry["requestBody"]["content"].get("application/json", {}).get("schema", {}).get("$ref")
		if ref and "requestBody" in op:
			generated = op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
			merge_request_schema(schemas[ref.rsplit("/", 1)[1]], schemas[generated.rsplit("/", 1)[1]])
		op["requestBody"] = entry["requestBody"]


def referenced(node: Any, components: dict[str, Any], found: set[str]) -> set[str]:
	"""The names of every schema reachable from `node`."""
	if isinstance(node, dict):
		ref = node.get("$ref")
		if isinstance(ref, str) and ref.startswith(REF_PREFIX):
			section, name = ref.removeprefix(REF_PREFIX).split("/")
			if f"{section}/{name}" not in found:
				found.add(f"{section}/{name}")
				referenced(components[section][name], components, found)
		for value in node.values():
			referenced(value, components, found)
	elif isinstance(node, list):
		for value in node:
			referenced(value, components, found)
	return found


def build() -> tuple[dict[str, Any], list[dict[str, str]]]:
	catalog = yaml.safe_load((HERE / "catalog.yaml").read_text(encoding="utf-8"))
	import_routes()
	info = catalog["info"]
	doc = build_openapi(
		app="oan_a2c",
		title=info["title"],
		version=info["version"],
		description=info["description"],
		servers=catalog["servers"],
		tags=catalog["tags"],
	)
	doc["info"] = info
	doc["security"] = catalog["security"]

	components = doc["components"]
	components["schemas"] |= copy.deepcopy(catalog["components"]["schemas"])
	components["responses"] = catalog["components"]["responses"]
	components["securitySchemes"] = catalog["components"]["securitySchemes"]

	for item in doc["paths"].values():
		for op in item.values():
			op.pop("description", None)
			if description := description_of(op["x-legacy-rpc-method"]):
				op["description"] = description
			op["operationId"] = op["operationId"].replace("_api_", "_", 1)
			success = next(iter(op["responses"].values()))["content"].get("application/json")
			if success and success["schema"].get("format") == "binary":
				success["schema"] = {"$ref": f"{REF_PREFIX}schemas/StandardSuccessResponse"}

	for path, item in catalog["operations"].items():
		for method, entry in item.items():
			op = doc["paths"].get(f"/api{path}", {}).get(method)
			if op is None:
				raise SystemExit(f"catalog.yaml describes {method.upper()} {path}, which no @route declares.")
			apply_entry(op, entry, components["schemas"])

	# oan_auth_service's endpoints this contract also publishes.
	for path, item in catalog["mirrored"].items():
		doc["paths"].setdefault(f"/api{path}", {}).update(item)

	used = referenced(doc["paths"], components, set())
	for section in ("schemas", "responses"):
		components[section] = {
			name: value for name, value in components[section].items() if f"{section}/{name}" in used
		}
	untiered = [
		f"{method.upper()} {path}"
		for path, item in catalog_free(doc, catalog)
		for method, op in item.items()
		if "x-gateway-tier" not in op
	]
	if untiered:
		raise SystemExit("Give these routes a gateway tier with @route(tier=...):\n" + "\n".join(untiered))
	return doc, catalog["servers"]


def catalog_free(doc: dict[str, Any], catalog: dict[str, Any]):
	"""The paths of this app's own routes, without the mirrored ones."""
	mirrored = {(f"/api{path}", method) for path, item in catalog["mirrored"].items() for method in item}
	for path, item in doc["paths"].items():
		yield path, {method: op for method, op in item.items() if (path, method) not in mirrored}


def main() -> None:
	doc, public_servers = build()
	write_specs(doc, HERE, public_servers, title=TITLE)


if __name__ == "__main__":
	main()
