app_name = "oan_a2c"
app_title = "OpenAgriNet Access to Credit"
app_publisher = "OpenAgriNet"
app_description = "Access to Credit platform as a DPG for the Open Agro Stack in Ethiopia"
app_email = "admin@openagrinet.org"
app_license = "mit"


# Apps
# ------------------

required_apps = ["oan_auth_service", "oan_messaging_service"]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "oan_a2c",
# 		"logo": "/assets/oan_a2c/logo.png",
# 		"title": "OpenAgriNet Access to Credit",
# 		"route": "/oan_a2c",
# 		"has_permission": "oan_a2c.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/oan_a2c/css/oan_a2c.css"
# app_include_js = "/assets/oan_a2c/js/oan_a2c.js"

# include js, css files in header of web template
# web_include_css = "/assets/oan_a2c/css/oan_a2c.css"
# web_include_js = "/assets/oan_a2c/js/oan_a2c.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "oan_a2c/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "oan_a2c/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "oan_a2c.utils.jinja_methods",
# 	"filters": "oan_a2c.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "oan_a2c.install.before_install"
# Install app-owned custom fields and roles. Runs on fresh install
# (patches are skipped there via set_all_patches_as_completed) and is idempotent.
after_install = "oan_a2c.setup.migrate.after_install"

# Re-assert those custom fields and roles on every migrate so already-provisioned sites
# stay self-healing when the definitions change.
after_migrate = [
	"oan_a2c.setup.migrate.after_migrate",
	"oan_a2c.a2c_marketplace.dashboard_rollup.ensure_built",
]

# Uninstallation
# ------------

# before_uninstall = "oan_a2c.uninstall.before_uninstall"
# after_uninstall = "oan_a2c.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "oan_a2c.utils.before_app_install"
# after_app_install = "oan_a2c.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "oan_a2c.utils.before_app_uninstall"
# after_app_uninstall = "oan_a2c.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "oan_a2c.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "oan_a2c.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

BANK_SCOPED = [
	"A2C Loan Product",
	"A2C Term Relationship",
	"A2C Loan Product Attribute Lookup",
	"A2C Loan Application",
	"A2C Loan Application Audit Event",
	"A2C Loan Status Stage",
]

# Which bank's records a user sees is their bank User Permission's call; the hooks below
# add only what it cannot say (status and source rules).
permission_query_conditions = {}
permission_query_conditions["A2C Loan Application"] = (
	"oan_a2c.a2c_marketplace.permissions.loan_application_scope_query"
)
# A2C Loan Product adds a catalog-visibility branch on top of bank scoping: a farmer
# browses across banks but only sees Active products. See permissions.py.
permission_query_conditions["A2C Loan Product"] = (
	"oan_a2c.a2c_marketplace.permissions.loan_product_scope_query"
)
has_permission = {d: "oan_a2c.a2c_marketplace.permissions.bank_scope_doc" for d in BANK_SCOPED}

# Fixtures
# --------

fixtures = [
	{
		"dt": "Workflow State",
		"filters": [["name", "in", ["Scheduled", "Completed", "Missed", "Cancelled"]]],
	},
	{
		"dt": "Workflow Action Master",
		"filters": [["name", "in", ["Complete", "Mark Missed", "Cancel"]]],
	},
	{
		"dt": "Workflow",
		"filters": [["name", "=", "A2C Visit Schedule Workflow"]],
	},
]

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	# The lead keeps one "Loan <state>" status per loan workflow state (lead_workflow.py).
	"Workflow": {"on_update": "oan_a2c.a2c_marketplace.lead_workflow.on_workflow_update"},
	"A2C Loan Product": {
		"after_insert": "oan_a2c.a2c_marketplace.stats_cache.on_product_change",
		"on_update": [
			"oan_a2c.a2c_marketplace.stats_cache.on_product_change",
		],
		"on_trash": [
			"oan_a2c.a2c_marketplace.stats_cache.on_product_change",
		],
	},
	# An agent is bound to the leads assigned to them by a User Permission on `assigned_to`.
	"User": {"on_update": "oan_a2c.a2c_marketplace.permissions.sync_lead_assignment_permission"},
	# A farmer's profile is bound to their account by a User Permission, like a bank's staff.
	"A2C Farmer Profile": {
		"on_update": "oan_a2c.a2c_marketplace.permissions.sync_farmer_profile_permission",
		"on_trash": "oan_a2c.a2c_marketplace.permissions.drop_farmer_profile_permission",
	},
	"A2C Loan Application": {
		"after_insert": "oan_a2c.a2c_marketplace.stats_cache.on_application_change",
		"on_update": [
			"oan_a2c.a2c_marketplace.stats_cache.on_application_change",
			# The lead behind a loan follows the loan's state, however the loan was saved.
			"oan_a2c.a2c_marketplace.lead_workflow.sync_lead_with_loan",
		],
		"on_trash": "oan_a2c.a2c_marketplace.stats_cache.on_application_change",
	},
	# Farmer SMS through oan_messaging_service (oan_a2c/oan_messaging/notify.py).
	"A2C Visit Schedule": {
		"after_insert": "oan_a2c.oan_messaging.notify.on_visit_insert",
		"on_update": "oan_a2c.oan_messaging.notify.on_visit_update",
	},
	# The assigned agent's SMS, with the next visit if there is one.
	"A2C Lead": {
		"after_insert": "oan_a2c.oan_messaging.notify.on_lead_insert",
		"on_update": "oan_a2c.oan_messaging.notify.on_lead_update",
	},
	"A2C Credit Information": {
		"after_insert": "oan_a2c.openagrinet_access_to_credit.doctype.a2c_credit_information.a2c_credit_information.sync_lead_loan_amount",
		"on_update": "oan_a2c.openagrinet_access_to_credit.doctype.a2c_credit_information.a2c_credit_information.sync_lead_loan_amount",
		"on_trash": "oan_a2c.openagrinet_access_to_credit.doctype.a2c_credit_information.a2c_credit_information.sync_lead_loan_amount",
	},
}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"hourly": [
		"oan_a2c.a2c_marketplace.stats_cache.reconcile_all_banks",
	],
	"daily": [
		"oan_a2c.a2c_marketplace.mds_geo_sync.enqueue_scheduled_sync",
	],
	# The public dashboard charts read only this snapshot, so this is how fresh they are.
	"cron": {
		"*/15 * * * *": [
			"oan_a2c.a2c_marketplace.dashboard_rollup.refresh",
			"oan_a2c.a2c_marketplace.bank_registry_sync.refresh",
		],
	},
}

# Testing
# -------

before_tests = "oan_a2c.tests.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "oan_a2c.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "oan_a2c.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "oan_a2c.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
before_request = ["oan_a2c.api.router.ensure_routes_registered"]
# Runs after oan_auth_service's auth hook has named the user.
auth_hooks = ["oan_a2c.api.auth.refuse_disabled_bank"]
# after_request = ["oan_a2c.utils.after_request"]

# Job Events
# ----------
# before_job = ["oan_a2c.utils.before_job"]
# after_job = ["oan_a2c.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# JWT validation, login, refresh and password flows live in oan_auth_service.
# Adds the DocPerm permissions, Fayda ID and bank binding to its GET /api/v1/auth/me response.
on_user_profile = ["oan_a2c.api.auth.on_user_profile"]
# Applies the A2C full-name rule to self-registration (A2C-566).
on_user_registered = ["oan_a2c.api.auth.on_user_registered"]
# Binds delegated Keycloak partner-realm users to their A2C Participating Bank via partner_id.
oan_auth_on_delegated_login = ["oan_a2c.api.auth.on_delegated_login"]

# Scopes oan_auth_service's /v1/admin/* endpoints (users, roles, permissions) to the roles and
# doctypes named "A2C" or "A2C <...>". Without it those endpoints answer 400.
oan_service_prefix = "A2C"

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
