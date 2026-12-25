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
| Two-factor login                                                           | `twoFactorAuth.enabled`                |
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

Outgoing Email Account is set by a System Manager. The integration admin has no access to it: whoever
changes the SMTP server receives the password reset links of every user.

## The integration admin

Role `A2C Integration Admin` has Desk access, can edit `A2C OpenG2P Settings` and `OAN Messaging Settings`,
and can only read the endpoint URLs (and `Verify SSL`) there. It cannot open `OAN IAM Service` or
`Email Account`.

- Give it to a named person with a working mailbox. Do not give it to demo or shared accounts.
- Anyone who can grant `A2C` roles, in Frappe or in the Keycloak client, can grant it.

Both settings DocTypes keep a change history (Version list). Frappe masks password fields, so replacing a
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

## Two-factor login

Off, and it stays off for now. It sends a code by email and covers password logins to Frappe. It does not cover
`/v1/auth/login` or the tokens that endpoint issues. Before turning it on:

1. A default outgoing Email Account exists and delivers.
2. Every Desk user, `Administrator` included, has a mailbox that receives mail.

To recover a locked-out site, run `bench --site <site> execute frappe.twofactor.disable` in the gunicorn pod.
