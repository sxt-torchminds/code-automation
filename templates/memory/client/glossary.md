# Glossary

What this client's business words mean, and what each one is in Odoo. The agent reads this file in every run and uses these
words in the design, on screens, in messages and in the code. Keep it short: only words that are the client's own, or that
mean something else here than in Odoo. No customer data, prices or passwords.

The two rows are examples: replace them.

| Word | What it means here | In Odoo | Not to be confused with |
|---|---|---|---|
| Job | A customer order for work on site, from quotation to invoice | `sale.order` | A job position (`hr.job`) |
| Site | The address where the work is done | `sale.order`, field `partner_shipping_id` | The customer's head office |
