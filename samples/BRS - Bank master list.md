# BRS: Bank master list

**Client:** Test Client · **System:** Odoo 20 Community · **Owner:** Finance

## Background

In Odoo 16 we had a Banks list under Contacts configuration. Each bank was set up once and bank accounts were
linked to it. Odoo 20 does not have this anymore: users type the bank name, BIC and address on every bank account.
Now the same bank is spelled in different ways and BIC codes are sometimes wrong, which causes problems with payments.

## Requirements

1. Bring back a bank master list like in Odoo 16 (bank name, BIC, address, contact details).
2. When creating a bank account, users should be able to pick the bank instead of typing its details.
3. Avoid duplicate banks and wrong BIC codes.
4. We should be able to stop using a bank without breaking the accounts that already use it.
5. Only admins maintain the bank list.

## Out of scope

Moving existing bank accounts to the new list. Payments and reports stay as they are.
