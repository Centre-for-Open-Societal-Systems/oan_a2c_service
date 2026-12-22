In the **`oan_a2c`** codebase, notifications are managed through two perspectives: **endpoints for managing notifications** (the notification bell/inbox) and **endpoints/triggers that cause A2C to generate and send notifications**.

---

### 1. Notification Management Endpoints (Domain 09: Notifications)

These are the REST endpoints defined in [`router.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/router.py#L611-L614) and implemented in [`oan_a2c/api/v1/notifications.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/v1/notifications.py):

| Method   | Endpoint                     | Handler                                                                                                                    | Description                                                                                                                                                |
| :------- | :--------------------------- | :------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/notifications`      | [`get_notifications`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/v1/notifications.py#L64) | Fetches paginated notifications and unread badge count for the authenticated user. Supports `read_status` (`unread`, `read`, `all`), `limit`, and `start`. |
| `PATCH`  | `/api/v1/notifications/read` | [`mark_read`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/v1/notifications.py#L118)        | Marks specific notifications as read (via `notification_ids`) or all unread notifications (`mark_all: true`).                                              |
| `DELETE` | `/api/v1/notifications`      | [`clear`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/v1/notifications.py#L140)            | Deletes specific notifications (via `notification_ids`) or all of the user's notifications (`clear_all: true`).                                            |

---

### 2. Endpoints & Triggers that Cause A2C to Send Notifications

A2C dispatches notifications internally using [`notify_users()`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/v1/notifications.py#L17) and [`notify_lead_event()`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/utils.py#L859). These write to Frappe's `Notification Log`, which pushes **real-time WebSocket updates** to the recipient's UI bell.

The following endpoints trigger these notifications:

#### A. Loan Applications

- **`POST /api/v1/applications/{id}/submit`** or **`POST /api/v1/loan-applications`**:
  - **Trigger:** When an application is created or submitted (`after_insert` or moving out of `"Active"` draft status in [`a2c_loan_application.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/openagrinet_access_to_credit/doctype/a2c_loan_application/a2c_loan_application.py#L88-L100)).
  - **Recipients:** Bank team members (excluding the actor).
  - **Notification:** _"New loan application submitted for {lead/name} ({loan_product})"_
- **`PATCH /api/v1/loan-applications/{id}/status`**:
  - **Trigger:** When an application's stage or status changes ([`a2c_loan_application.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/openagrinet_access_to_credit/doctype/a2c_loan_application/a2c_loan_application.py#L101-L136)).
  - **Recipients:** Bank team members.
  - **Notification:** _"Loan application {name} is now {stage_name}"_

#### B. Loan Catalog / Products

- **`POST /api/v1/banks/me/products`**:
  - **Trigger:** When a new product is created with status `"Pending Approval"` ([`a2c_loan_product.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/a2c_marketplace/doctype/a2c_loan_product/a2c_loan_product.py#L16)).
  - **Recipients:** Bank Admins.
  - **Notification:** _"Loan product {name} submitted for review"_
- **`PATCH /api/v1/banks/me/products/{id}/status`**:
  - **Trigger:** When a product's status changes (e.g., to Active, Suspended, Archived) ([`a2c_loan_product.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/a2c_marketplace/doctype/a2c_loan_product/a2c_loan_product.py#L140-L152)).
  - **Recipients:** Bank Admins and Bank Agents.
  - **Notification:** _"Loan product {product_name} is now {status}"_

#### C. Inbound Webhooks (External Events Notifying Agents)

- **`POST /api/v1/webhooks/leads`**:
  - **Trigger:** Inbound CRM lead event received ([`webhooks.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/v1/webhooks.py#L86-L114)).
  - **Recipients:** The lead's assigned agent (`assigned_to`).
  - **Notification:** _"New inbound lead captured ({lead_source})"_ or _"New inbound event on lead ({lead_source})"_.
- **`POST /api/v1/webhooks/consent-data`**:
  - **Trigger:** OpenG2P delivers consented farmer profile data ([`webhook_consent_data.py`](file:///Users/arnav/Code/frappe_local/frappe-bench/apps/oan_a2c/oan_a2c/api/v1/webhook_consent_data.py#L417-L448)).
  - **Recipients:** The lead's assigned agent.
  - **Notification:** _"Consent data received for lead"_ or _"Consent data processing failed"_.

---

### 3. Outbound Notifications (SMS, Email, Third-Party)

- A2C does not maintain outbound SMS/email gateways or outbound webhooks for notifications.
- For OTP delivery during consent (`POST /api/v1/consent/otp`), the OTP message is sent directly by the external **OpenG2P / Fayda** identity provider, not sent out by A2C.
