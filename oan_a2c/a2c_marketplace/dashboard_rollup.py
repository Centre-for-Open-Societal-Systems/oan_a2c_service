"""Dashboard rollup: the only reader of A2C's transactional tables for the dashboards.

The public dashboard charts (api/v1/dashboard.py) never aggregate loan
applications, consents or farmer profiles on a request. The scheduler folds
them into A2C Dashboard Snapshot every 15 minutes and the charts are built from
that table alone:

- Today's rows are replaced on every refresh; earlier days stay as they were at
  midnight, the only record of past figures.
- A2C has no immutable event stream to count by day -- an application's outcome
  moves until it is decided, and trends are cohorts by the month it was lodged --
  so every refresh rebuilds the whole snapshot. At A2C's volume that is a
  handful of grouped reads.
- Only counts, sums and maxima are stored, by bank, place and the other
  dimensions the charts slice on, so any filter combination stays exact. Figures
  that are distinct counts (farmers, consents, shares) do not add up across
  banks, so those families also carry a programme-wide row with an empty bank.

This is the same shape as the grievance service's rollups (oan_grievance_service
services/dashboard_rollup.py): scheduled refresh, database lock, as_of.
"""

import json
from collections import defaultdict

import frappe
from frappe.query_builder import DocType
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.utils import getdate, now_datetime
from pypika.functions import NullIf, Trim

from oan_a2c.a2c_marketplace.administrative_area import CODE_FIELDS, location_codes
from oan_a2c.a2c_marketplace.farmer_identity import FILLED_PROFILE_FILTER
from oan_a2c.a2c_marketplace.loan_workflow import (
	draft_state,
	entry_state,
	rejected_states,
	successful_states,
	terminal_states,
)

SNAPSHOT = "A2C Dashboard Snapshot"
AS_OF_DEFAULT = "a2c_dashboard_as_of"
LOCK_KEY = "a2c_dashboard_rollup"
LOCK_TIMEOUT = 30 * 60  # seconds; longer than any healthy refresh

APPROVED = "APPROVED"
IN_PROGRESS = "IN_PROGRESS"
PENDING = "PENDING"
DECLINED = "DECLINED"
CANCELLED = "CANCELLED"
DELIVERED = "DELIVERED"
FAILED = "FAILED"

UNSPECIFIED = "Unspecified"
REASON_NOT_RECORDED = "Reason not recorded"
MAX_REASON_LENGTH = 120

# The dashboards bucket applications into outcomes derived from the loan workflow state,
# never from a stage label (tenant-defined free text; see stages.py): a successful
# terminal state is APPROVED, a declined one DECLINED, any other terminal one CANCELLED.
# Undecided applications are split at the state a submitted draft enters: one still there
# has not been picked up yet (PENDING), one past it is being assessed (IN_PROGRESS).
# The draft, the farmer's private pre-submission stage, is excluded exactly as stats_cache
# and loan_application_scope_query exclude it for bank users.

CONSENT_OUTCOME = {
	"Approved": APPROVED,
	"Draft": PENDING,
	"Pending OTP": PENDING,
	"Rejected": DECLINED,
	"Failed": DECLINED,
}

LoanApplication = DocType("A2C Loan Application")
FarmerProfile = DocType("A2C Farmer Profile")
ConsentRequest = DocType("A2C Consent Request")
ConsentData = DocType("A2C Consent Data")
AuditEvent = DocType("A2C Loan Application Audit Event")

FIELDS = (
	"family",
	"bank",
	"first_bank",
	"region",
	"woreda",
	"region_key",
	"woreda_key",
	*CODE_FIELDS,
	"outcome",
	"product",
	"month",
	"dataset",
	"reason",
	"total",
	"records",
	"requested_value",
	"approved_value",
	"last_seen",
	"details",
)

_REASON_PREFIX = "Reason:"


def norm(value) -> str:
	"""How a place name is matched: lower-cased, whitespace collapsed."""
	return " ".join(str(value or "").split()).lower()


def label(value) -> str:
	return " ".join(str(value or "").split()) or UNSPECIFIED


def refresh():
	"""Rebuild today's snapshot. Returns what it did, or None if a refresh was already running."""
	# A Redis lock with a timeout: a worker that dies mid-run lets it expire
	# instead of blocking later runs. The raw client does not prefix keys by site.
	lock = frappe.cache.lock(f"{frappe.local.site}:{LOCK_KEY}", timeout=LOCK_TIMEOUT)
	if not lock.acquire(blocking=False):
		frappe.logger().info("A2C dashboard rollup skipped: another refresh is running")
		return None
	try:
		now = now_datetime()
		today = getdate(now)
		# Consents feed two families; read them once.
		consents = _consent_facts()
		rows = [
			*_application_rows(),
			*_farmer_rows(),
			*_consent_rows(consents),
			*_share_rows(consents),
			*_decline_rows(),
			*_provider_rows(),
		]
		frappe.db.delete(SNAPSHOT, {"snapshot_date": today})
		_insert(today, now, rows)
		frappe.db.set_default(AS_OF_DEFAULT, str(now))
		return {"as_of": now, "rows": len(rows)}
	finally:
		try:
			lock.release()
		except Exception:  # expired while running; nothing left to release
			pass


def as_of():
	"""When the snapshot was last refreshed, or None if it never has been."""
	value = frappe.db.get_default(AS_OF_DEFAULT)
	return frappe.utils.get_datetime(value) if value else None


def ensure_built():
	"""after_migrate: queue a first build on a site that has none yet."""
	if frappe.flags.in_test or frappe.db.exists(SNAPSHOT):
		return
	frappe.enqueue(
		"oan_a2c.a2c_marketplace.dashboard_rollup.refresh",
		queue="long",
		job_id=LOCK_KEY,
		deduplicate=True,
		enqueue_after_commit=True,
	)


def _row(family, **values):
	row = dict.fromkeys(FIELDS)
	row.update(family=family, **values)
	for text in ("bank", "first_bank", "region", "woreda", "region_key", "woreda_key", *CODE_FIELDS):
		row[text] = row[text] or ""
	for number in ("total", "records"):
		row[number] = int(row[number] or 0)
	for number in ("requested_value", "approved_value"):
		row[number] = float(row[number] or 0)
	return row


def _place(region, woreda, area=None) -> dict:
	region = " ".join(str(region or "").split())
	woreda = " ".join(str(woreda or "").split())
	codes = frappe.local_cache("a2c_area_codes", area or "", lambda: location_codes(area))
	return {
		"region": region,
		"woreda": woreda,
		"region_key": norm(region),
		"woreda_key": norm(woreda),
		**codes,
	}


def _place_key(place: dict) -> tuple:
	"""What tells two places apart: woreda names repeat, so the codes count too."""
	return tuple(place[f] for f in ("region_key", "woreda_key", *CODE_FIELDS))


def _insert(today, now, rows):
	if not rows:
		return
	frappe.db.bulk_insert(
		SNAPSHOT,
		("name", "creation", "modified", "owner", "modified_by", "snapshot_date", *FIELDS),
		[
			(
				frappe.generate_hash(length=12),
				now,
				now,
				"Administrator",
				"Administrator",
				today,
				*(row[f] for f in FIELDS),
			)
			for row in rows
		],
	)


def _chunks(items: list, size: int = 500):
	for i in range(0, len(items), size):
		yield items[i : i + size]


# Families
# --------
# Every read below runs unscoped and with ignore_permissions: a programme-wide
# total has to span every bank. Bank scoping stops one tenant reading another's
# records; no record leaves this module, only the aggregates it writes.


def _geo(field_on_profile):
	"""The place of an application: its farmer's profile, with blanks read as unknown."""
	return NullIf(Trim(field_on_profile), "")


def _outcome(row) -> str:
	if row.status in successful_states():
		return APPROVED
	if row.status in rejected_states():
		return DECLINED
	if row.status in terminal_states():
		return CANCELLED
	if row.status == entry_state():
		return PENDING
	return IN_PROGRESS


def _application_rows() -> list[dict]:
	"""Applications by bank, outcome, place, product and the month they were lodged."""
	region = _geo(FarmerProfile.region)
	woreda = _geo(FarmerProfile.woreda)
	month = LoanApplication.creation_month
	product = Coalesce(
		NullIf(Trim(LoanApplication.loan_product_name), ""), NullIf(Trim(LoanApplication.loan_type), "")
	)
	rows = (
		frappe.qb.from_(LoanApplication)
		.left_join(FarmerProfile)
		.on(FarmerProfile.name == LoanApplication.farmer_profile)
		.where(LoanApplication.status != draft_state())
		.select(
			LoanApplication.bank.as_("bank"),
			LoanApplication.status.as_("status"),
			region.as_("region"),
			woreda.as_("woreda"),
			FarmerProfile.administrative_area.as_("area"),
			product.as_("product"),
			month.as_("month"),
			Count("*").as_("applications"),
			Sum(Coalesce(LoanApplication.requested_amount, LoanApplication.loan_amount, 0)).as_("requested"),
			Sum(Coalesce(LoanApplication.approved_amount, 0)).as_("approved"),
		)
		.groupby(
			LoanApplication.bank,
			LoanApplication.status,
			region,
			woreda,
			FarmerProfile.administrative_area,
			product,
			month,
		)
		.run(as_dict=True)
	)

	merged: dict[tuple, dict] = {}
	for row in rows:
		outcome = _outcome(row)
		place = _place(row.region, row.woreda, row.area)
		key = (row.bank or "", outcome, *_place_key(place), row.product or "", str(row.month))
		target = merged.setdefault(
			key,
			_row(
				"application",
				bank=row.bank,
				outcome=outcome,
				product=row.product or "",
				month=row.month,
				**place,
			),
		)
		target["total"] += int(row.applications)
		target["requested_value"] += float(row.requested or 0)
		if outcome == APPROVED:
			target["approved_value"] += float(row.approved or 0)
	return list(merged.values())


def _farmer_rows() -> list[dict]:
	"""Enrolled farmers per place, programme-wide and per bank they applied to."""
	# Only profiles consent has filled: the empty one a farmer's first Fayda lookup
	# creates (A2C-563) is not an enrolled farmer.
	places = {
		p.name: _place(p.region, p.woreda, p.administrative_area)
		for p in frappe.get_all(
			"A2C Farmer Profile",
			filters=FILLED_PROFILE_FILTER,
			fields=["name", "region", "woreda", "administrative_area"],
			ignore_permissions=True,
		)
	}
	counts: dict[tuple, int] = defaultdict(int)
	for place in places.values():
		counts[("", _place_key(place))] += 1
	applied = (
		frappe.qb.from_(LoanApplication)
		.select(LoanApplication.bank, LoanApplication.farmer_profile)
		.where(LoanApplication.status != draft_state())
		.where(LoanApplication.farmer_profile.isnotnull())
		.distinct()
		.run(as_dict=True)
	)
	for a in applied:
		place = places.get(a.farmer_profile)
		if place and a.bank:
			counts[(a.bank, _place_key(place))] += 1

	# A key is a place's normalised name; show the first spelling seen for it.
	shown = {}
	for place in places.values():
		shown.setdefault(_place_key(place), place)
	return [_row("farmer", bank=bank, total=n, **shown[key]) for (bank, key), n in counts.items()]


def _consent_facts() -> list[dict]:
	"""One row per consent: status, place (its farmer profile's), fields, and the banks that used it."""
	consents = frappe.get_all(
		"A2C Consent Request",
		fields=["name", "status", "websub_delivered", "modified"],
		ignore_permissions=True,
	)
	if not consents:
		return []
	names = [c.name for c in consents]

	places: dict[str, tuple] = {}
	fields: dict[str, list[str]] = defaultdict(list)
	banks: dict[str, list[str]] = defaultdict(list)
	for chunk in _chunks(names):
		for p in frappe.get_all(
			"A2C Farmer Profile",
			filters={"consent_id": ["in", chunk]},
			fields=["consent_id", "region", "woreda", "administrative_area"],
			order_by="creation asc",
			ignore_permissions=True,
		):
			places.setdefault(p.consent_id, (p.region, p.woreda, p.administrative_area))
		for d in frappe.get_all(
			"A2C Consent Data",
			filters={"parent": ["in", chunk], "parenttype": "A2C Consent Request"},
			fields=["parent", "field_name"],
			ignore_permissions=True,
		):
			fields[d.parent].append(label(d.field_name))
		for a in frappe.get_all(  # bank-scope-exempt: programme-wide rollup, writes bank ids and counts only
			"A2C Loan Application",
			filters={"consent_id": ["in", chunk]},
			fields=["consent_id", "bank"],
			order_by="creation asc",
			ignore_permissions=True,
		):
			if a.bank and a.bank not in banks[a.consent_id]:
				banks[a.consent_id].append(a.bank)

	for c in consents:
		c["place"] = _place(*places.get(c.name, (None, None)))
		c["fields"] = fields.get(c.name, [])
		c["banks"] = banks.get(c.name, [])
	return consents


def _consent_rows(consents: list[dict]) -> list[dict]:
	"""Consent requests by outcome and place, programme-wide and per bank that used them."""
	counts: dict[tuple, int] = defaultdict(int)
	places: dict[tuple, dict] = {}
	for c in consents:
		outcome = CONSENT_OUTCOME.get(c.status, PENDING)
		for bank in ("", *c["banks"]):
			key = (bank, outcome, _place_key(c["place"]))
			counts[key] += 1
			places.setdefault(key, c["place"])
	return [
		_row("consent", bank=bank, outcome=outcome, total=n, **places[(bank, outcome, place)])
		for (bank, outcome, place), n in counts.items()
	]


def _share_rows(consents: list[dict]) -> list[dict]:
	"""Registry data shares: approved consents are share requests, failed ones failed shares.

	`share` rows count shares and the fields they carried; `share_dataset` rows
	split them by requested field (its name only, never a value). `first_bank` is
	the bank of the first application that used the consent, which a fault is
	attributed to.
	"""
	shares: dict[tuple, dict] = {}
	datasets: dict[tuple, dict] = {}
	for c in consents:
		if c.status not in ("Approved", "Failed"):
			continue
		outcome = FAILED if c.status == "Failed" else DELIVERED if c.websub_delivered else PENDING
		first_bank = c["banks"][0] if c["banks"] else ""
		seen = getdate(c.modified)
		place = c["place"]
		for bank in ("", *c["banks"]):
			key = (bank, outcome, first_bank, _place_key(place))
			s = shares.setdefault(
				key, _row("share", bank=bank, outcome=outcome, first_bank=first_bank, **place)
			)
			s["total"] += 1
			s["records"] += len(c["fields"])
			for dataset in c["fields"] or [UNSPECIFIED]:
				d = datasets.setdefault(
					(*key, dataset),
					_row(
						"share_dataset",
						bank=bank,
						outcome=outcome,
						first_bank=first_bank,
						dataset=dataset,
						**place,
					),
				)
				d["total"] += 1
				if not d["last_seen"] or seen > d["last_seen"]:
					d["last_seen"] = seen
	return [*shares.values(), *datasets.values()]


def _decline_rows() -> list[dict]:
	"""Declined applications by bank, place and the reason the bank gave.

	Reasons come from the audit trail: update_loan_status writes the reason into the
	Rejected transition's event ("...\\nReason: <text>"); the latest rejection wins.
	The reason is stored verbatim here and only published by the chart once enough
	applications share it (api/v1/dashboard.py).
	"""
	region = _geo(FarmerProfile.region)
	woreda = _geo(FarmerProfile.woreda)
	declined = (
		frappe.qb.from_(LoanApplication)
		.left_join(FarmerProfile)
		.on(FarmerProfile.name == LoanApplication.farmer_profile)
		.where(LoanApplication.status == "Rejected")
		.select(
			LoanApplication.name.as_("name"),
			LoanApplication.bank.as_("bank"),
			region.as_("region"),
			woreda.as_("woreda"),
			FarmerProfile.administrative_area.as_("area"),
			Coalesce(LoanApplication.requested_amount, LoanApplication.loan_amount, 0).as_("requested"),
		)
		.run(as_dict=True)
	)
	if not declined:
		return []

	reason_by_app: dict[str, str] = {}
	for chunk in _chunks([d.name for d in declined]):
		events = (
			frappe.qb.from_(AuditEvent)
			.select(AuditEvent.loan_application, AuditEvent.event_description, AuditEvent.creation)
			.where(AuditEvent.loan_application.isin(chunk))
			.where(AuditEvent.event_type == "Status Changed")
			.where(AuditEvent.event_description.like("%(Rejected)%"))
			.orderby(AuditEvent.creation)
			.run(as_dict=True)
		)
		for event in events:
			reason = _reason(event.event_description)
			if reason:
				reason_by_app[event.loan_application] = reason

	merged: dict[tuple, dict] = {}
	for app in declined:
		reason = reason_by_app.get(app.name) or REASON_NOT_RECORDED
		place = _place(app.region, app.woreda, app.area)
		key = (app.bank or "", reason, _place_key(place))
		r = merged.setdefault(key, _row("decline", bank=app.bank, reason=reason, **place))
		r["total"] += 1
		r["requested_value"] += float(app.requested or 0)
	return list(merged.values())


def _reason(description) -> str | None:
	for line in str(description or "").splitlines():
		if line.startswith(_REASON_PREFIX):
			text = line[len(_REASON_PREFIX) :].strip()
			if text:
				return text[:MAX_REASON_LENGTH]
	return None


def _provider_rows() -> list[dict]:
	"""Every participating bank, with the display fields the provider panels show."""
	return [
		_row(
			"provider",
			bank=p.name,
			details=json.dumps(
				{
					"bank_name": p.bank_name,
					"bank_code": p.bank_code,
					"brand_name": p.brand_name,
					"entity_type": p.entity_type,
					"status": p.status,
					"onboarded_on": str(getdate(p.creation)),
				}
			),
		)
		for p in frappe.get_all(
			"A2C Participating Bank",
			fields=["name", "bank_name", "bank_code", "brand_name", "entity_type", "status", "creation"],
			ignore_permissions=True,
		)
	]
