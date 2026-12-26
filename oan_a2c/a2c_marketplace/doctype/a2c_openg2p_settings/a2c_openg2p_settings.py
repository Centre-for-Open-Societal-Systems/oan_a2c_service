# Copyright (c) 2026, OAN and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class A2COpenG2PSettings(Document):
	def validate(self):
		# Endpoints are joined with absolute paths, so a trailing slash would
		# produce `//consent/v1/...`. Frappe checks the URL format (options: URL)
		# but does not trim, so strip it here for every URL field on the doctype.
		for df in self.meta.get("fields", {"fieldtype": "Data", "options": "URL"}):
			self.set(df.fieldname, (self.get(df.fieldname) or "").rstrip("/"))

		for fieldname in ("national_id_pattern", "farmer_id_pattern"):
			pattern = (self.get(fieldname) or "").strip()
			if pattern:
				try:
					re.compile(pattern)
				except re.error as err:
					label = self.meta.get_label(fieldname)
					frappe.throw(_("Invalid {0}: {1}").format(_(label), str(err)))

	def on_update(self):
		# Only a change to what the sync reads queues one. A deploy saves these settings twice
		# with nothing new, and two syncs queued together fail on each other's writes.
		changed = self.has_value_changed("mds_base_url") or self.has_value_changed("mds_geo_sync_enabled")
		if changed and cint(self.mds_geo_sync_enabled) and (self.mds_base_url or "").strip():
			from oan_a2c.a2c_marketplace import mds_geo_sync

			mds_geo_sync.enqueue_sync(after_commit=True)
