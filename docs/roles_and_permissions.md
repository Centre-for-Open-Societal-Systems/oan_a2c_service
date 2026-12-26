# Roles and Permissions (Technical Reference)

When this document and the code disagree, the code is correct. Update this document.

Access answers three separate questions, each with its own mechanism:

| Question                            | Mechanism                                                                                               | Where                                                              |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------ |
| May this user do X to this doctype? | DocPerm, enforced by `@require_permission` on the endpoint                                              | `permissions` array in each doctype JSON                           |
| Whose records does this user see?   | A User Permission linking the user to a bank or a farmer profile, applied by Frappe to every Link to it | `User Permission` rows                                             |
| What else limits the rows?          | Hooks, only for rules a User Permission cannot state (status, source, assignment)                       | `oan_a2c/a2c_marketplace/permissions.py`, registered in `hooks.py` |

Role names appear in DocPerm, in workflow transitions and in provisioning, never in
scoping. `oan_a2c/a2c_marketplace/roles.py` holds the canonical names.

## Roles

| Role                    | Audience                                       | Bound to             |
| ----------------------- | ---------------------------------------------- | -------------------- |
| `A2C Administrator`     | Platform operator                              | nothing (sees all)   |
| `A2C Bank Admin`        | Lender, manages one bank                       | a bank               |
| `A2C Bank Agent`        | Lender staff                                   | a bank               |
| `A2C Bank Helpdesk`     | Lender helpdesk, assigns leads                 | a bank               |
| `A2C ATI Helpdesk`      | Platform helpdesk, assigns leads               | nothing              |
| `A2C Development Agent` | Field agent who helps farmers                  | nothing              |
| `A2C Farmer`            | Borrower, self-service                         | their farmer profile |
| `A2C Bank Applicant`    | Signed up to register a bank, may do only that | nothing              |
| `System Manager`        | Site admin                                     | nothing (sees all)   |

`A2C Administrator` is a role, not Frappe's built-in `Administrator` user, which bypasses
every check in Frappe core. The access token carries no user kind; the client reads the
`permissions` list from `GET /api/v1/auth/me`.

Farmers cannot self-register. Only `A2C Bank Applicant` is in `jwt_self_registerable_roles`
(`setup/migrate.py`); a bank admin comes from `register_bank`.

## Which rows a user sees

### Bank users

A bank user is bound by a `User Permission` on `A2C Participating Bank`. It is created by
`register_bank`, by the team invite in `seller/onboarding.py`, and for partner-realm
logins by `on_delegated_login` in `api/auth.py` (from `partner_id`). Frappe narrows
every doctype with a `bank` Link (Loan Product, Term Relationship, the attribute lookup, Loan
Application, the audit events, Loan Status Stage) to that bank in `get_list`, `get_doc` and
Link validation.

A user with no bank row is on the platform side. So a bank role must never exist without
its row: the `unbind_bank_roles_without_bank` patch removes bank roles from users who lack one.

### Farmers

A farmer is bound by a `User Permission` on `A2C Farmer Profile`, kept in step with the
profile's `user` by `sync_farmer_profile_permission`. The profile is created at the
farmer's first sign-in: `on_delegated_login` calls `ensure_profile` for the `beneficiary`
(national ID) login option, and a failure refuses the login. Frappe applies the row to the
profile itself and to `A2C Loan Application.farmer_profile`, so a farmer sees their own
applications, including ones an agent raised for them. A farmer who has not completed
consent has an empty profile (`is_filled_profile`), not none.

`A2C Consent Request` and `A2C Saved Product` use the `if_owner` DocPerm flag (`*` in the
matrix below), not a hook.

### Strict user permissions

`setup_strict_user_permissions` (run on install and migrate) sets System Settings
`apply_strict_user_permissions`. Without it Frappe lets a record with an empty Link through
to a user who has a User Permission on that Link. With it, an empty `bank` or
`farmer_profile` is hidden from bank users and farmers.

### What the hooks add

| Hook                                              | Doctype              | Rule                                                                                                                                                                                                           |
| ------------------------------------------------- | -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loan_application_scope_query` / `bank_scope_doc` | A2C Loan Application | A bank user cannot read a draft; a Development Agent does not see `Self Service` applications; a farmer's own applications are let through, narrowed to them by the User Permission; a platform admin sees all |
| `loan_product_scope_query` / `bank_scope_doc`     | A2C Loan Product     | Everyone with no bank (farmers, Development Agents, helpdesks, platform admins) sees only Active products of Active banks; bank users are narrowed to their bank by the User Permission                        |

### Custom permission types

Rules the standard rights cannot say are Frappe Permission Types
(`openagrinet_access_to_credit/permission_type/`). They are ticked per role in Role
Permission Manager, like `read` or `write`.

| Permission                 | Allows                                                          | Held by default                                                                     |
| -------------------------- | --------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| `A2C Lead:work`            | Act on a lead: consent, profile, comments, visits, applications | Development Agent, Bank Agent, both helpdesks, Administrator, System Manager        |
| `A2C Lead:reject`          | Reject a lead the user can see                                  | Development Agent, Bank Agent, both helpdesks, Administrator, System Manager        |
| `A2C Lead:view_loan_terms` | A bank user sees its bank's loan terms in a lead's timeline     | Bank Helpdesk, Administrator, System Manager (reading applications also shows them) |

`A2C Bank Admin` holds none of these: it reads leads without working them.

### Leads: two levels, no hook

1. DocPerm `read` on `A2C Lead` decides who sees leads at all.
2. Of those, whoever may also `write` leads (helpdesks, admins) sees every lead, and so does a Bank Admin, who only views
   them (no write on leads, visits or credit information; lead actions are refused). Agents, who
   read without writing, hold a User Permission (`allow` = `User`, `for_value` = themselves,
   `applicable_for` = `A2C Lead`) that narrows the Link field `assigned_to` to them; strict
   mode hides unassigned leads from them. `sync_lead_assignment_permission` (a `User`
   doc event) adds and removes the row as the user's roles change.

`frappe.get_all` and `frappe.db.get_all` bypass the User Permission and the hooks. A call
on a bank-scoped doctype must pass `bank_filters(base=...)` or carry a `# bank-scope-exempt`
comment with a reason; `tests/test_bank_scope_enforcement.py` enforces this.

### Classification helpers

They say which kind of user is calling, so a hook can pick a rule. None grants access.

| Helper                    | True when                                                                                                                                  |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `get_user_bank`           | the bank the user is bound to; none means the platform side                                                                                |
| `get_user_farmer_profile` | the user has a User Permission on a farmer profile; also decides who sees an unmasked Fayda ID (`hides_fayda_id`: everyone but the farmer) |
| `is_platform_admin`       | the user can delete `A2C Participating Bank` (DocPerm)                                                                                     |
| `can_manage_all_leads`    | the user can write `A2C Lead` (DocPerm)                                                                                                    |

## Endpoint gates

- `@require_permission(doctype, ptype)` (from `oan_auth_service`) refuses a caller without
  that DocPerm, and checks the record when given `doc=`.
- `@bank_scoped` resolves the caller's bank from the session and injects it as `bank`;
  a caller with none is refused (a user who may register a bank is told no bank is assigned).
- `assert_bank_active` blocks bank-side product writes while the bank is not Active.
- Status moves go through the Frappe workflows (`apply_status_transition`); the workflow's
  `allowed` role authorises the transition.

## DocPerm matrix

R read, W write, C create, D delete, `*` only the user's own records (`if_owner`). Row
scope applies on top of these.

| Doctype                           | Admin | SysMgr | BankAdm | BankAgt | BankHD | ATIHD | DevAgt | Farmer | Applicant |
| --------------------------------- | ----- | ------ | ------- | ------- | ------ | ----- | ------ | ------ | --------- |
| A2C Administrative Area           | RWC   | RWC    | R       | R       | —      | —     | R      | R      | —         |
| A2C Dashboard Snapshot            | —     | R      | —       | —       | —      | —     | —      | —      | —         |
| A2C Loan Product                  | RWCD  | RWCD   | RWCD    | RWC     | R      | R     | R      | R      | —         |
| A2C Loan Product Attribute Lookup | RWCD  | RWCD   | R       | R       | —      | —     | —      | —      | —         |
| A2C Loan Product Audit Event      | RWCD  | RWCD   | R       | R       | —      | —     | RC     | —      | —         |
| A2C Loan Status Stage             | RWCD  | RWCD   | RWCD    | R       | —      | —     | —      | —      | —         |
| A2C Participating Bank            | RWCD  | RWCD   | RW      | R       | R      | —     | —      | —      | C         |
| A2C Term                          | RWCD  | RWCD   | R       | R       | —      | —     | —      | —      | —         |
| A2C Term Category                 | RWCD  | RWCD   | R       | —       | —      | —     | —      | —      | —         |
| A2C Term Relationship             | RWCD  | RWCD   | RWCD    | RWCD    | —      | —     | —      | —      | —         |
| A2C Term Tag                      | RWCD  | RWCD   | R       | —       | —      | —     | —      | —      | —         |
| A2C Consent Request               | RWCD  | RWCD   | —       | RWC     | RWC    | RWC   | RWC    | RWC\*  | —         |
| A2C Credit Information            | RWCD  | RWCD   | R       | RWC     | RWC    | RWC   | RWC    | —      | —         |
| A2C Farmer Profile                | RWCD  | RWCD   | —       | RWC     | RWC    | RWC   | RWCD   | RW     | —         |
| A2C Lead                          | RWCD  | RWCD   | R       | R       | RWC    | RWC   | R      | —      | —         |
| A2C Lead Audit Event              | RWCD  | RWCD   | —       | RC      | RC     | RC    | RC     | —      | —         |
| A2C Loan Application              | RWCD  | RWCD   | R       | R       | —      | —     | RWC    | RWC    | —         |
| A2C Loan Application Audit Event  | RWCD  | RWCD   | R       | R       | —      | —     | RC     | —      | —         |
| A2C Saved Product                 | RWCD  | RWCD   | RWCD\*  | RWCD\*  | —      | —     | RWCD\* | RWCD\* | —         |
| A2C Visit Schedule                | RWCD  | RWCD   | R       | RWC     | RWC    | RWC   | RWC    | —      | —         |
