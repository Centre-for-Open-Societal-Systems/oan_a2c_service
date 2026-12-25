"""
Single source of truth for oan_a2c role names and groupings.

Tiers (highest to lowest privilege over bank data):
  - A2C Administrator     : platform admin, unbound by bank isolation (sees all banks).
                            This is the app ROLE "A2C Administrator" (which already
                            holds DocPerm across every doctype); distinct from Frappe's
                            built-in `Administrator` USER, which bypasses via core.
  - Bank Admin            : manages one bank; scoped by its A2C Participating Bank
                            User Permission
  - Bank Agent            : operates within one bank; scoped likewise
  - Bank Applicant        : signed up to register a bank and may do only that; becomes
                            Bank Admin, bound to the new bank, when it registers

Other roles:
  - Development Agent     : platform-side field agent who helps farmers apply
                            (often on their behalf). Operates across banks, so
                            it is bank-unbound — bank tenant isolation does not
                            apply. What it can *do* per doctype (e.g. edit
                            applications but only read the product catalog) is
                            standard RBAC via DocPerm, a separate axis from this.

What a user may do is decided by DocPerm and which bank's records it sees by its bank
binding alone, never by these names. They remain for the setup, workflows and patches
that create and assign the roles.

IMPORTANT: a role name is the Frappe `Role` document's identifier. Changing a
value here is a DATA MIGRATION (a frappe.rename_doc patch plus updates to every
doctype permission JSON, workflow definition and fixture that references it) —
never just an edit. Import these constants everywhere instead of hardcoding the
strings, so the exact casing/spacing is defined in exactly one place.
"""

ADMIN_ROLE = "A2C Administrator"
BANK_ADMIN_ROLE = "A2C Bank Admin"
BANK_AGENT_ROLE = "A2C Bank Agent"
BANK_HELPDESK_ROLE = "A2C Bank Helpdesk"
ATI_HELPDESK_ROLE = "A2C ATI Helpdesk"
DEVELOPMENT_AGENT_ROLE = "A2C Development Agent"
FARMER_ROLE = "A2C Farmer"
BANK_APPLICANT_ROLE = "A2C Bank Applicant"
# Opens the OAN programme dashboards: read on the dashboard snapshot, nothing else.
DASHBOARD_VIEWER_ROLE = "A2C Dashboard Viewer"
# Sets the third-party integration credentials in the Desk, without System Manager.
INTEGRATION_ADMIN_ROLE = "A2C Integration Admin"
