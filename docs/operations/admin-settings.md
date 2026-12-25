# Who sets which setting

Infrastructure wiring belongs to Helm and Kubernetes Secrets. Third-party credentials can belong to a
named integration admin who sets them in the Frappe Desk.

## How an upgrade treats a desk edit

The `site-settings` Job (`oan_a2c/setup/site_settings.py`) runs on every install and upgrade. A non-empty
Helm value or Secret key overwrites what is in the database. An empty value or a missing key keeps it.

So a setting is desk-owned only when neither the values nor the Secret carries it. The chart creates none
of the Secrets below and every key is optional.

## Helm values (DevOps)

| Setting                                                                    | Values key                             |
| -------------------------------------------------------------------------- | -------------------------------------- |
| Sign-in providers (`OAN IAM Service`)                                      | `iamServices`                          |
| Endpoint URLs, register ids, realms, `partner_id` (`A2C OpenG2P Settings`) | `openg2pSettings`                      |
| MDS geography URL and switch                                               | `mdsGeography`                         |
| SMS gateway `enabled` and `base_url` (`OAN Messaging Settings`)            | `messagingSettings`                    |
| Desk source addresses                                                      | `desk.allowlist` in the gateway values |

`enabled` in `messagingSettings` is written on every upgrade: change it in Helm, not in the Desk.

## Secrets or Desk (decide per environment, per key)

| Setting                         | Secret and key                                                                              |
| ------------------------------- | ------------------------------------------------------------------------------------------- |
| OpenG2P partner client and user | `oan-a2c-openg2p-partner`: `client_id`, `client_secret`, `username`, `password`             |
| Staff-realm service account     | `oan-a2c-openg2p-staff`: `client_id`, `client_secret`                                       |
| 8028 and Telegram credentials   | `oan-a2c-messaging`: `client_secret`, `client_key`, `callback_secret`, `telegram_bot_token` |

- Team-managed: leave the key out of the Secret. The integration admin sets it in the Desk.
- Must be reproducible on a rebuild: keep the key in the Secret. Desk edits are lost on the next upgrade.

## Desk only

Partner private key and `partner_kid`, consent defaults, national ID format, 8028 certificates, SMS batch
and retention limits, recipient allowlist.

## The integration admin

The site settings Job creates one Desk user that holds only `A2C Integration Admin`.

It can edit: `OAN IAM Service`, `OAN Messaging Settings`, `A2C OpenG2P Settings`, `Email Account` (read, write, create).

It can only read: endpoint URLs, `Verify SSL`, and the IAM fields that decide trusted tokens and roles (`application`, `client_id`, `provider_id`, `default_roles`). It cannot create or delete those records.

The role also reads, writes and creates `Email Account`, to set up outgoing and incoming mail. No field of it is
locked, so whoever holds the role can point mail at another server and receive the password reset links sent
through it. Give it only to a trusted, named person.

|          |                                                                 |
| -------- | --------------------------------------------------------------- |
| Username | `integration-admin` (`integrationAdmin.username`)               |
| Email    | `integration-admin@a2c.oan.internal` (`integrationAdmin.email`) |
| Password | generated into Secret `a2c-integration-admin`, key `password`   |

```bash
kubectl -n a2c get secret a2c-integration-admin -o jsonpath='{.data.password}' | base64 -d
```

To bring your own password, create a Secret with key `password` and name it in
`integrationAdmin.existingSecret`.

- The Job never changes the password or email of an existing user. Change them in the Desk; the Secret
  then holds only the first password.
- The placeholder email receives no mail, so password reset needs a real address first.
- Creating the user turns on **Allow Login using User Name** in System Settings.
- Anyone who can grant this role, in Frappe or in the Keycloak client, can use it to give others the same
  access.

The settings DocTypes keep a change history (Version list). Frappe masks password fields, so replacing a
secret with one of the same length leaves no entry.

## Reaching the Desk

The dev and staging desks are public: `desk.allowlist` in their gateway values is empty.

**Production must set `desk.allowlist` to its VPN address range** in the production gateway values,
before the desk is published. For example:

```yaml
desk:
  allowlist:
  - <VPN CIDR>
```

- Users then need a VPN peer, and the desk host must resolve to an address that reaches APISIX through
  the VPN. A request over the public address shows the internet address and is refused.
- The allowlist works only if APISIX sees the real client address. Behind a proxy or load balancer that
  replaces it, do not publish a desk route.
- Check first that no other service calls the desk host.
