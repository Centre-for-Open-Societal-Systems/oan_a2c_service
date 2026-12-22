# User Roles Guide

OAN A2C connects farmers who need loans with banks that offer them. Five kinds
of users work on the platform. This guide explains, for each one, what they do,
what they can do, and what they cannot do.

For the technical rules behind this guide, see
[roles_and_permissions.md](roles_and_permissions.md).

## Who is who

| User                   | In one line                                                           |
| ---------------------- | --------------------------------------------------------------------- |
| Platform Administrator | Runs the marketplace and approves banks.                              |
| Bank Admin             | Owns one bank's presence: profile, loan products and team.            |
| Bank Agent             | Works inside one bank: prepares products and decides on applications. |
| Development Agent      | Field worker who helps farmers find and apply for loans.              |
| Farmer                 | Borrower who browses loans and applies.                               |

## How a loan moves

---

## Platform Administrator

You run the marketplace. You make sure only real, checked banks can offer
loans, and you keep the shared list of loan categories and tags in order.

**Your flow**

1. Review a new bank's details and documents.
2. Approve the bank so it can start publishing loans.
3. Keep the loan categories and tags up to date.
4. Help banks and farmers when something goes wrong.

**You can**

- See every bank, every loan product and every loan application.
- Approve, suspend or reactivate a bank.
- Create loan categories, tags and terms that all banks use.
- Publish, archive or reject any loan product.
- Promote a Bank Agent to Bank Admin, and manage any bank user.
- Set up a bank's loan stages for it.
- Use the back-office admin screens.

**You cannot**

- Submit, approve or reject a loan application. That is the farmer's, the
  agent's and the bank's job.
- Manage another Platform Administrator, or change your own account from the
  team screen.

```mermaid
sequenceDiagram
    actor Admin as Platform Administrator
    participant P as Platform
    actor Bank as Bank Admin

    Bank->>P: Register bank and upload documents
    P->>Admin: New bank waiting for review
    Admin->>P: Check documents
    Admin->>P: Approve bank
    P->>Bank: Bank is active, you can publish loans
    Admin->>P: Add loan categories and tags
    Admin->>P: Review loan products across banks
```

---

## Bank Admin

You own your bank's presence on the marketplace. You set up the bank, decide
which loans go live, and manage your team.

**Your flow**

1. Sign up and register your bank.
2. Upload your bank's documents and wait for approval.
3. Invite your Bank Agents.
4. Create loan products, or review the ones your agents drafted, and publish them.
5. Set up the stages your bank uses to process applications.
6. Review submitted applications and approve or reject them.

**You can**

- Sign up on your own and register your bank.
- Edit your bank's profile and upload its documents.
- Invite Bank Agents, update them, disable them and reset their passwords.
- Create, edit, delete and publish your bank's loan products.
- Archive or reject a product.
- Set up your bank's loan stages.
- See your bank's applications once the farmer or agent has submitted them.
- Approve or reject an application.
- See the history of changes on your products and applications.

**You cannot**

- See or change anything that belongs to another bank.
- See an application before it has been submitted.
- Edit the details of an application. You can only decide on it.
- Approve your own bank. The Platform Administrator does that.
- Invite or promote another Bank Admin.
- Manage Development Agents or Farmers, or change your own account from the team screen.
- Create new loan categories or tags. You can only use the existing ones.
- See leads, farmer profiles or field visit records.

```mermaid
sequenceDiagram
    actor BA as Bank Admin
    participant P as Platform
    actor Admin as Platform Administrator
    actor Agent as Bank Agent
    actor F as Farmer / Development Agent

    BA->>P: Sign up and register bank
    BA->>P: Upload bank documents
    Admin->>P: Approve bank
    BA->>P: Invite Bank Agent
    P->>Agent: Account with temporary password
    Agent->>P: Draft loan product
    BA->>P: Review and publish product
    F->>P: Submit loan application
    P->>BA: Application ready for review
    BA->>P: Approve or reject
    P->>F: Decision shown
```

---

## Bank Agent

You work inside one bank. You prepare loan products and process the
applications that farmers submit.

**Your flow**

1. Accept your invitation and set your own password.
2. Draft loan products and add their details and categories.
3. Ask your Bank Admin to publish them.
4. Review submitted applications for your bank.
5. Approve or reject each application.

**You can**

- See your bank's profile.
- Create and edit loan products for your bank.
- Add categories and tags to your bank's products.
- See your bank's loan stages.
- See your bank's applications once they are submitted.
- Approve or reject an application.
- See the history of changes on your bank's products and applications.

**You cannot**

- See or change anything that belongs to another bank.
- Publish, archive or reject a product. Your Bank Admin does that.
- Delete a loan product.
- Edit the details of an application, upload files to it, or assign it to a
  loan officer.
- Change your bank's loan stages.
- Edit the bank profile, upload bank documents, or manage other users.
- See leads, farmer profiles or field visit records.

```mermaid
sequenceDiagram
    actor Agent as Bank Agent
    participant P as Platform
    actor BA as Bank Admin

    Agent->>P: Set password from invitation
    Agent->>P: Draft loan product
    Agent->>P: Add categories and terms
    Agent->>BA: Ask to publish
    BA->>P: Publish product
    P->>Agent: New application submitted
    Agent->>P: Review application
    Agent->>P: Approve or reject
```

---

## Development Agent

You work in the field. You meet farmers, check their details, get their
consent, and apply for loans on their behalf. You work with all banks.

**Your flow**

1. Pick up a new lead (from a phone call or added by you).
2. Schedule and record a visit with the farmer.
3. Collect the farmer's consent and create their profile.
4. Record their credit information and mark the lead as verified.
5. Find a suitable loan from any bank and start an application.
6. Upload supporting documents and submit the application.
7. Mark the lead as processed. The lead closes on its own when the bank decides.

**You can**

- Create leads, update them, mark them verified, processed, dormant or rejected,
  and reactivate dormant ones.
- Schedule farmer visits and update their status.
- Collect consent, create and edit farmer profiles, and record credit information.
- Browse published loan products from every bank.
- Create loan applications for farmers, upload documents, and submit them.
- Assign an application to a loan officer.

**You cannot**

- See applications that a farmer made on their own.
- See loan products that are not yet published.
- Create or change loan products, categories, tags or loan stages.
- Approve or reject an application, or close a lead as granted. The bank does that.
- Delete leads, consents, credit records or applications.
- Approve banks or manage any user.

```mermaid
sequenceDiagram
    actor DA as Development Agent
    actor F as Farmer
    participant P as Platform
    actor Bank as Bank Admin / Agent

    P->>DA: New lead
    DA->>F: Visit farmer
    F->>DA: Give consent
    DA->>P: Create farmer profile and credit record
    DA->>P: Mark lead verified
    DA->>P: Choose a loan and start application
    DA->>P: Upload documents and submit
    DA->>P: Mark lead processed
    Bank->>P: Approve or reject application
    P->>DA: Lead closed as granted or rejected
```

---

## Farmer

You are looking for a loan. You can browse loans from all banks, save the ones
you like, and apply yourself. A Development Agent may also apply for you.

**Your flow**

1. Sign up.
2. Give consent and complete your profile.
3. Browse loans and save the ones you like.
4. Start an application and fill it in.
5. Submit it when it is ready.
6. Check its status until the bank decides.

**You can**

- Sign up on your own.
- See and edit your own profile.
- Give consent for your data to be used.
- Browse published loans from every bank.
- Save and remove loans from your saved list.
- Create applications and edit them until you submit.
- Submit your applications.
- See all your applications, including ones a Development Agent made for you.

**You cannot**

- See another farmer's profile or applications.
- See loans that a bank has not published yet.
- Change an application after you submit it.
- Approve, reject or withdraw an application.
- Delete your profile or your applications.
- See leads, credit records, visit records or bank data.

```mermaid
sequenceDiagram
    actor F as Farmer
    participant P as Platform
    actor Bank as Bank Admin / Agent

    F->>P: Sign up
    F->>P: Give consent and complete profile
    F->>P: Browse loans
    F->>P: Save a loan
    F->>P: Start application
    F->>P: Submit application
    P->>Bank: Application ready for review
    Bank->>P: Approve or reject
    F->>P: Check decision
```
