# Functional specification: Customer reference code

**Client:** Test Client · **System:** Odoo 20 Community · **Requested by:** Sales operations · **Priority:** Normal

## 1. Background

Sales staff identify customers by a short reference code printed on our paperwork (for example `ACME01`). Today the
code is typed into the Notes field, so it is inconsistent, can be duplicated and cannot be searched. We want a proper
field on the contact.

## 2. Requirements

1. Every contact has a field **Reference code** on the contact form, next to the Tax ID.
2. The code is stored in capital letters. Whatever the user types (`acme01`, ` Acme01 `) is saved as `ACME01`:
   spaces at the start and end are removed and letters become capitals.
3. Allowed characters: letters A to Z and digits 0 to 9, between 3 and 12 characters. Anything else is refused
   with a clear message that says what is allowed.
4. Two contacts cannot have the same code (compared after it is turned into capitals). Trying to save a duplicate is
   refused with a message that names the contact that already has the code.
5. The code is optional for individuals but **required for companies** (contacts with "Company" ticked).
6. Users can search contacts by reference code from the contacts list search bar, and the code is shown as a column
   in the contacts list view.

## 3. Out of scope

- Sales orders, invoices and reports do not change.
- No import or migration of existing codes from the Notes field.

## 4. Acceptance (how we will check it)

- Typing ` acme01 ` on a company saves `ACME01`.
- Saving a company without a code is refused; saving an individual without a code is accepted.
- Saving `AB` (too short), `ACME-01` (a dash) or a 13-character code is refused with a clear message.
- Saving a second contact with code `acme01` when `ACME01` exists is refused and the message names the first contact.
- Searching `ACME01` in the contacts list finds the contact.
