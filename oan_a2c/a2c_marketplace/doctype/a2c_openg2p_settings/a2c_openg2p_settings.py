# Copyright (c) 2026, OAN and contributors
# For license information, please see license.txt

from frappe.model.document import Document
from frappe.utils import cint


class A2COpenG2PSettings(Document):
	def validate(self):
		# Endpoints are joined with absolute paths, so a trailing slash would
		# produce `//consent/v1/...`. Frappe checks the URL format (options: URL)
		# but does not trim, so strip it here for every URL field on the doctype.
		for df in self.meta.get("fields", {"fieldtype": "Data", "options": "URL"}):
			self.set(df.fieldname, (self.get(df.fieldname) or "").rstrip("/"))

	def on_update(self):
		if cint(self.mds_geo_sync_enabled) and (self.mds_base_url or "").strip():
			from oan_a2c.a2c_marketplace import mds_geo_sync

			mds_geo_sync.enqueue_sync(after_commit=True)
