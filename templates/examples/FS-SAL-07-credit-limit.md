# FS-SAL-07 Credit limit check on sales order confirmation

| Field | Value |
|---|---|
| Client | pilot (test client) |
| System | Odoo 20.0 Community |
| Category | Enhancement |
| Module area | Sales |
| Author / date | Example specification for testing the framework, 17 Dec 2026 |

> This is a sample functional specification. It is the design document's worked example, used to test
> the framework end to end. It describes no real client.

## 1. Business goal

Sales staff sometimes confirm orders for customers who already owe too much. The company wants Odoo to
stop a sales order from being confirmed when the customer's unpaid invoices plus the new order exceed
the customer's credit limit, unless a Sales Manager confirms it.

## 2. Requirements

| ID | Requirement |
|---|---|
| REQ-1 | When a user confirms a sales order, Odoo adds the customer's unpaid posted invoices (amount due) and the total of this order, in company currency. |
| REQ-2 | If that sum is greater than the customer's credit limit, confirmation is blocked with a message that shows the limit, the amount due and the order total. |
| REQ-3 | Users in the group *Sales / Administrator* (Sales Manager) may confirm anyway. The override is written in the order's chatter with the user and the amounts. |
| REQ-4 | Customers with no credit limit set (0) are not checked. |
| REQ-5 | Draft invoices and cancelled invoices are not counted. |

## 3. Acceptance criteria

| ID | Given | When | Then |
|---|---|---|---|
| AC-1 | a customer with credit limit 10,000, unpaid invoices of 8,000, and an order of 3,000 | a salesperson confirms the order | confirmation is blocked and the message shows 10,000 / 8,000 / 3,000 |
| AC-2 | the same customer and order | a Sales Manager confirms the order | the order is confirmed and the chatter shows the override with the amounts |
| AC-3 | a customer with credit limit 10,000, unpaid invoices of 5,000, and an order of 3,000 | a salesperson confirms the order | the order is confirmed as in standard Odoo |
| AC-4 | a customer with no credit limit (0) | a salesperson confirms any order | the order is confirmed as in standard Odoo |
| AC-5 | a customer with credit limit 10,000, a draft invoice of 9,000 and no posted unpaid invoices, and an order of 3,000 | a salesperson confirms the order | the order is confirmed (draft invoices are not counted) |

## 4. Sample data

| Customer | Credit limit | Unpaid posted invoices | Draft invoices |
|---|---|---|---|
| Azure Interior | 10,000 | 8,000 | 0 |
| Deco Addict | 10,000 | 5,000 | 0 |
| Gemini Furniture | 0 (none) | 20,000 | 0 |
| Lumber Inc | 10,000 | 0 | 9,000 |

All amounts in company currency (MYR).

## 5. Non-functional needs

- The check must not slow down order confirmation noticeably (under 1 second for a customer with 500 open invoices).
- Messages in English; field labels follow the client's glossary in the memory repository.
- No change to standard Odoo code: extension only.

## 6. Out of scope

Quotations (draft orders), multi-company credit limits, and blocking deliveries or invoices.
