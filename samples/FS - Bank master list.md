# FS: Bank master list

**Client:** Test Client · **System:** Odoo 20 Community · **Ref:** BRS – Bank master list

## 1. Menu

Add **Banks** under Contacts › Configuration, same as Odoo 16. Only admins can create or change banks; other users
can view them.

## 2. Bank

Fields: Bank Name (mandatory), BIC, address (street, city, state, zip, country), phone, email.

- BIC should be valid and saved in capital letters.
- No two banks with the same BIC.
- Banks can be archived.
- Show how many bank accounts use the bank.

## 3. Bank account

Add a **Bank** field on the bank account. When the user selects a bank, fill in the bank name, BIC and address
from the bank. Accounts without a bank should still work as today.

## 4. Rules

- An archived bank cannot be selected for new accounts.
- A bank that is used by bank accounts cannot be deleted.

## 5. Testing

- Create a bank, select it on a bank account, check the details are filled in.
- Duplicate or invalid BIC is not allowed.
- Archive a bank: existing accounts keep it, new accounts cannot select it.
