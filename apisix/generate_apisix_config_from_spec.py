#!/usr/bin/env python3
"""
generate_apisix_config_from_spec.py

Generates the ADC gateway configuration (adc.yaml) and the APISIX Ingress Controller
resources (k8s/templates, the oan-a2c-gateway Helm chart) for the A2C REST API directly
from openapi_v1.public.yaml. Shared logic lives in oan_auth_service/gateway_apisix.py.

The throttling tiers are TIERS below; each endpoint names its own with `@route(tier=...)`.

Usage:
    python3 apisix/generate_apisix_config_from_spec.py
"""

import copy
import re
from pathlib import Path

from oan_auth_service import gateway_apisix as gw

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
SPEC_PATH = REPO_ROOT / "openapi" / "openapi_v1.public.yaml"
# The internal spec keeps `x-gateway-tier`, which the public contract drops.
INTERNAL_SPEC_PATH = REPO_ROOT / "openapi" / "openapi_v1.yaml"
OUTPUT_PATH = SCRIPT_DIR / "adc.yaml"
K8S_DIR = SCRIPT_DIR / "k8s" / "templates"
APP = "oan-a2c"
SITE_NAME = "${FRAPPE_SITE_NAME}"
# False: Frappe's JWT middleware verifies bearer tokens, as in the other OAN apps.
GATEWAY_JWT = False

API_UPSTREAM = gw.upstream(
	host_env="OAN_A2C_UPSTREAM_HOST",
	port_env="OAN_A2C_UPSTREAM_PORT",
	# Frappe picks the site from the Host header, so send the site name, not the gateway's.
	pass_host="rewrite",
	upstream_host=SITE_NAME,
	timeout={"connect": 5, "send": 20, "read": 20},
	retries=2,
)
API_UPSTREAM["nodes"][0]["host"] = "${OAN_A2C_UPSTREAM_HOST}"

# Throttling tiers. Defaults are a starting point for a review with real traffic data
# before go-live, not a final SLA. `limit_by: "consumer"` needs the caller authenticated;
# `"ip"` is for tiers with no caller to key on (pre-auth, public files).
TIERS = {
	"public-auth": {
		"limit_by": "ip",
		"minute": 5,
		"hour": 30,
		"policy": "redis",
		"note": "Login/registration/password-recovery. Tight, IP-keyed, to blunt "
		"credential stuffing before it reaches Frappe's own lockout logic.",
	},
	"authenticated-core": {
		"limit_by": "consumer",
		"minute": 120,
		"hour": 4000,
		"policy": "redis",
		"note": "Identity/profile/notifications -- any signed-in caller, low cost per call.",
	},
	"farmer-app": {
		"limit_by": "consumer",
		"minute": 90,
		"hour": 3000,
		"policy": "redis",
		"note": "Consumer-facing app traffic: catalog browse, farmer applications, consent capture.",
	},
	"bank-partner-standard": {
		"limit_by": "consumer",
		"minute": 300,
		"hour": 15000,
		"policy": "redis",
		"note": "Bank/partner integration traffic -- onboarding, cataloging, underwriting reads.",
	},
	"crm-internal": {
		"limit_by": "consumer",
		"minute": 600,
		"hour": 30000,
		"policy": "redis",
		"note": "Development Agent / internal CRM tooling -- trusted, higher-volume, still capped.",
	},
	"webhooks-inbound": {
		"limit_by": "consumer",
		"minute": 3000,
		"hour": 120000,
		"policy": "redis",
		"note": "Server-to-server receivers (OpenG2P, telco IVR). IP-allowlisted separately; "
		"the cap here protects against a misbehaving upstream, not abuse.",
	},
	"static-assets": {
		"limit_by": "ip",
		"minute": 3000,
		"hour": 100000,
		"policy": "redis",
		"note": "Public files (/files/*). IP-keyed of necessity: browsers do not send "
		"Authorization on <img> subresource requests, so there is no consumer to key on. "
		"Deliberately loose -- a single catalog page pulls ~40 images, and carrier-grade NAT "
		"puts many users behind one address. Once a CDN fronts this path the origin sees only "
		"cache misses and this can be tightened.",
	},
	"public-dashboards": {
		"limit_by": "ip",
		"minute": 600,
		"hour": 20000,
		"policy": "redis",
		"note": "Programme dashboard charts: aggregate-only reads by the OAN dashboards, "
		"authenticated by the viewer's Bearer token and role check in Frappe. Same number as "
		"RATE_LIMIT_PER_MINUTE in oan_a2c/api/v1/dashboard.py.",
	},
	"uploads": {
		"limit_by": "consumer",
		"minute": 10,
		"hour": 200,
		"policy": "redis",
		"note": "Document upload endpoints -- expensive, low-frequency by nature. Paired with "
		"request-size-limiting; see README for the pre-signed-URL migration note.",
	},
}

# Tier of each operation, keyed by (METHOD, PATH) as openapi_v1.public.yaml spells them. This
# app's own routes declare theirs with `@route(tier=...)`; these are oan_auth_service's endpoints
# that the spec also publishes.
MIRRORED_TIERS = {
	("POST", "/v1/auth/register"): "public-auth",
	("POST", "/v1/auth/login"): "public-auth",
	("POST", "/v1/auth/password/forgot"): "public-auth",
	("POST", "/v1/auth/password/reset"): "public-auth",
	("POST", "/v1/auth/password/initial"): "public-auth",
	# Tiers of oan_auth_service (gw.AUTH_TIERS), as the other OAN apps throttle them.
	("GET", "/v1/auth/iam/providers"): "auth-public-read",
	("POST", "/v1/auth/iam/login"): "auth-credentials",
	# Not credential guessing, and every UI user shares the UI server's address: at the
	# `public-auth` rate, sign-out was refused and the SSO session lived on (A2C-642).
	("POST", "/v1/auth/refresh"): "auth-session",
	("POST", "/v1/auth/logout"): "auth-session",
	("GET", "/v1/auth/me"): "authenticated-core",
	("GET", "/v1/notifications"): "authenticated-core",
	("PATCH", "/v1/notifications"): "authenticated-core",
	("DELETE", "/v1/notifications"): "authenticated-core",
	("GET", "/v1/notifications/{notification_id}"): "authenticated-core",
	("PATCH", "/v1/notifications/{notification_id}"): "authenticated-core",
	("DELETE", "/v1/notifications/{notification_id}"): "authenticated-core",
}

# Spec security scheme -> auth label. Every other operation is bearer or public.
KEY_AUTH_SCHEMES = {"PartnerApiKeyAuth": "partner-key"}

# Key-auth consumers, prefixed with the app because consumer names are global in APISIX.
# Keys are secret references resolved by APISIX from its own
# environment, never literals in this repo. In Kubernetes each key comes from the
# Secret named after the consumer instead (see gateway_apisix.to_crd_consumer).
PARTNER_CONSUMERS = {
	"a2c-openg2p-consent-webhook": "A2C_OPENG2P_CONSENT_WEBHOOK_KEY",
	"a2c-bank-loan-status-webhook": "A2C_BANK_LOAN_STATUS_WEBHOOK_KEY",
}
# The telco IVR vendor also calls grievance with the same key, so its consumer is shared
# (gateway_apisix.SHARED_CONSUMERS) and not created by this app's chart.
PARTNER_SHARED_CONSUMERS = [gw.IVR_VENDOR_CONSUMER]
# Each partner endpoint and the one consumer allowed to call it. The endpoints share a
# tier, so build_document puts them in one route; split_partner_routes splits it per
# consumer, so one partner's key cannot call another partner's endpoint.
PARTNER_ENDPOINTS = {
	"/v1/webhooks/consent-data": "a2c-openg2p-consent-webhook",
	"/v1/webhooks/leads": gw.IVR_VENDOR_CONSUMER,
}

# Partner routes reach Frappe as a dedicated, login-disabled service user: the gateway
# replaces whatever Authorization the partner sent with `token <api_key>:<api_secret>`.
# `set` overwrites unconditionally, so a partner cannot smuggle its own credential through.
FRAPPE_SERVICE_AUTHORIZATION = "$env://A2C_FRAPPE_SERVICE_AUTHORIZATION"

# Source addresses allowed on the partner routes, on top of key-auth. Development
# defaults (loopback and RFC1918); narrow to the partners' egress CIDRs before go-live.
WEBHOOK_ALLOWED_CIDRS = [
	"127.0.0.1/32",
	"::1/128",
	"10.0.0.0/8",
	"172.16.0.0/12",
	"192.168.0.0/16",
]

HELM_VALUES = {
	"OAN_A2C_UPSTREAM_HOST": ".Values.web.serviceName",
	"OAN_A2C_UPSTREAM_EXTERNAL_HOST": ".Values.web.externalHosts",
	"FRAPPE_SITE_NAME": ".Values.siteName",
	"WEB_PORT": ".Values.web.port",
}
HELM_REQUIRED = {"OAN_A2C_UPSTREAM_HOST", "FRAPPE_SITE_NAME", "APISIX_REDIS_HOST"}
# The third placeholder is the address of Frappe in another cluster, for a central gateway.
HELM_BACKENDS = {
	f"{APP}-service-v1": (
		"${OAN_A2C_UPSTREAM_HOST}",
		"${WEB_PORT}",
		"${OAN_A2C_UPSTREAM_EXTERNAL_HOST}",
	),
}


def spec_routes(spec: dict) -> list[dict]:
	routes = gw.spec_routes(spec)
	for r in routes:
		op = spec["paths"][r["path"]][r["method"].lower()]
		for requirement in op.get("security", spec.get("security", [])):
			for scheme in requirement:
				r["auth"] = KEY_AUTH_SCHEMES.get(scheme, r["auth"])
	return routes


def route_tiers(internal_spec: dict) -> dict[tuple[str, str], str]:
	"""(method, public path) -> tier, from `x-gateway-tier`, which only the internal spec keeps.

	Not `openapi_generator.tier_overrides`: that module needs frappe, and the gateway deploy
	runs this script without it.
	"""
	return {
		(method.upper(), gw.public_path(path)): op["x-gateway-tier"]
		for path, item in internal_spec["paths"].items()
		for method, op in item.items()
		if "x-gateway-tier" in op
	}


def by_consumer(limit: dict) -> dict:
	"""A key-auth route knows its caller, so each consumer gets its own bucket."""
	limit = copy.deepcopy(limit)
	for rule in limit["rules"]:
		rule["key"] = rule["key"].replace("$remote_addr", "$consumer_name")
	return limit


def add_key_auth(service: dict) -> None:
	rewrite = service["plugins"]["proxy-rewrite"]
	for route in service["routes"]:
		if route["labels"]["auth"] != "partner-key":
			continue
		plugins = route["plugins"]
		plugins["limit-count"] = by_consumer(plugins["limit-count"])
		plugins["key-auth"] = {"header": "apikey", "hide_credentials": True}
		plugins["ip-restriction"] = {"whitelist": list(WEBHOOK_ALLOWED_CIDRS)}
		# A route-level proxy-rewrite replaces the service's, so repeat its uri rewrite.
		plugins["proxy-rewrite"] = {
			**copy.deepcopy(rewrite),
			"headers": {"set": {"Authorization": FRAPPE_SERVICE_AUTHORIZATION}},
		}


def split_partner_routes(service: dict) -> None:
	"""Replace each partner-key route with one route per consumer, holding only the
	endpoints in PARTNER_ENDPOINTS for that consumer. An unlisted endpoint stops the
	generator rather than being left open to every partner."""
	routes = []
	for route in service["routes"]:
		if route["labels"]["auth"] != "partner-key":
			routes.append(route)
			continue
		by_consumer_uris: dict[str, list[str]] = {}
		for uri in route["uris"]:
			if uri not in PARTNER_ENDPOINTS:
				raise gw.GatewayConfigError(f"Partner endpoint {uri} has no consumer in PARTNER_ENDPOINTS.")
			by_consumer_uris.setdefault(PARTNER_ENDPOINTS[uri], []).append(uri)
		for consumer, uris in sorted(by_consumer_uris.items()):
			split = copy.deepcopy(route)
			split["name"] = f"{route['name']}-{consumer.removeprefix('a2c-')}"
			split["uris"] = uris
			split["plugins"]["consumer-restriction"] = {"whitelist": [consumer]}
			routes.append(split)
	service["routes"] = routes


def static_files_route(tier: dict) -> dict:
	"""Public files (/files/*) are not API operations, so they are not in the spec. Not
	/private/files, which Frappe serves only after its permission check. No auth: a
	browser sends no Authorization on <img> requests. The keys are opaque and immutable,
	so responses may be cached indefinitely."""
	return {
		"name": f"{APP}-static-public-files",
		"description": tier["note"],
		"labels": {"app": APP, "tier": "static-assets", "auth": "public"},
		"uris": ["/files/*"],
		"methods": ["GET", "HEAD"],
		"plugins": {
			"limit-count": gw.limit_count(tier, GATEWAY_JWT, "public"),
			"response-rewrite": {
				"headers": {"set": {"Cache-Control": "public, max-age=31536000, immutable"}}
			},
		},
	}


# `/files/*` is served by the Frappe nginx Service, not gunicorn: gunicorn answers it with a 404,
# which the route's immutable Cache-Control then pins in browsers. The API routes stay on `web`.
# gw.write_helm_templates has no per-route backend, so the files rule is patched here; `files`
# is optional and falls back to `web`.
FILES_BACKEND = """\
{{- $files := .Values.files | default dict }}
{{- if $files.serviceName }}
    backends:
    - serviceName: {{ $files.serviceName | quote }}
      servicePort: {{ $files.port | default 8080 }}
{{- else if .Values.web.externalHosts }}"""


def route_files_to_nginx(path: Path) -> None:
	text = path.read_text(encoding="utf-8")
	rule = re.search(r"^  - name: static-public-files\n.*?(?=^  - name: |\Z)", text, re.M | re.S)
	if not rule:
		raise SystemExit(f"static-public-files rule not found in {path}")
	patched, n = re.subn(
		r"^\{\{- if \.Values\.web\.externalHosts \}\}", FILES_BACKEND, rule[0], count=1, flags=re.M
	)
	if n != 1:
		raise SystemExit(f"static-public-files backend block not found in {path}")
	path.write_text(text.replace(rule[0], patched), encoding="utf-8")


def consumers() -> list[dict]:
	return [
		*(
			{
				"username": name,
				"labels": {"app": APP},
				"plugins": {"key-auth": {"key": f"$env://{env_name}"}},
			}
			for name, env_name in sorted(PARTNER_CONSUMERS.items())
		),
		*(gw.shared_consumer(name, APP) for name in PARTNER_SHARED_CONSUMERS),
	]


def auth_admin_routes(routes):
	"""oan_auth_service's `/v1/admin/*` routes (users, roles, permissions).

	This app mirrors the rest of oan_auth_service's endpoints in its own spec, so
	`gw.with_auth_routes` would refuse the duplicates. The admin routes are not
	mirrored, so only they are taken from oan_auth_service's spec.
	"""
	auth = gw.reconcile(gw.spec_routes(gw.load_spec(gw.AUTH_SPEC_PATH)), gw.AUTH_TIER_OVERRIDES)
	admin = [r for r in auth if r["path"].startswith("/v1/admin/")]
	clash = {(r["method"], r["path"]) for r in routes} & {(r["method"], r["path"]) for r in admin}
	if clash:
		raise gw.GatewayConfigError(
			"Declared by both this app and oan_auth_service:\n"
			+ "\n".join(f"  {m} {p}" for m, p in sorted(clash))
		)
	return admin


def main():
	spec = gw.load_spec(SPEC_PATH)
	tiers = {**MIRRORED_TIERS, **route_tiers(gw.load_spec(INTERNAL_SPEC_PATH))}
	routes = gw.reconcile(spec_routes(spec), tiers)
	routes += auth_admin_routes(routes)
	doc = gw.build_document(
		routes,
		app=APP,
		tiers={**TIERS, **gw.AUTH_TIERS},
		api_upstream=API_UPSTREAM,
		service_plugins=gw.service_plugins(
			methods="GET,POST,PATCH,PUT,DELETE,OPTIONS", credentials=True, max_body_mb=20
		),
		gateway_jwt=GATEWAY_JWT,
	)
	service = doc["services"][0]
	add_key_auth(service)
	split_partner_routes(service)
	service["routes"].append(static_files_route(TIERS["static-assets"]))
	doc["consumers"] = consumers()

	provenance = [
		f"Source Spec: {spec['info']['title']} v{spec['info']['version']}",
		"Generated by generate_apisix_config_from_spec.py -- do not hand-edit;",
		"change an endpoint's `@route(tier=...)` or TIERS and re-run.",
	]
	gw.write_document(doc, OUTPUT_PATH, ["A2C ADC config (adc lint|validate|diff|sync)", *provenance])
	gw.write_helm_templates(
		doc,
		K8S_DIR,
		["A2C APISIX Ingress Controller resources", *provenance],
		app=APP,
		backends=HELM_BACKENDS,
		values=HELM_VALUES,
		required=HELM_REQUIRED,
		ints={"WEB_PORT"},
	)
	route_files_to_nginx(K8S_DIR / "apisix-route.yaml")
	gw.report(OUTPUT_PATH, routes, doc, spec)


if __name__ == "__main__":
	gw.cli(main)
