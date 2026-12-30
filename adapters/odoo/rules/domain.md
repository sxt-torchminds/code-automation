# The client's business: words, objects and rules

Settle the business before the code. Odoo already decides how data is organised, so this is about fitting the client's
business onto Odoo's models, not about building layers beside them.

## Words

- `memory/client/glossary.md`, when the client has one, says what their words mean and which Odoo model or field each
  one is; lessons that start with "Term:" (memory/client/lessons.md) add to it. Use those words,
  spelled the same, in the spec, labels, messages, tests and the names of new models and fields.
- Say it once per meaning: one word for one thing, also when the documents use two.
- A word that is in neither the glossary nor Odoo, or that means something else at this client than in Odoo, goes into
  the spec with its meaning. Ask when two meanings lead to a different design.
- An existing Odoo field keeps its label and name unless the spec asks for another one.

## Settle in the design (analyse)

- The business object: what is this about, in the client's words? Which standard model already is that object? Extend it.
  A new model needs a reason: a thing with its own life, or a list the client maintains.
- What belongs to what: which record owns the data, what happens to its parts when it is deleted, archived or copied,
  and does it belong to one company or to all?
- States: which ones exist, who or what moves a record from one to the next, and what may still change in each? Use the
  states Odoo has before adding one.
- Rules that must always hold ("an order on hold is never confirmed"): list them. For each, every way the record can
  change: screen, import, portal, scheduled action, another module.
- Outside this change: which related objects stay as they are, and which module owns them?
- Other modules: which of the client's modules and its OCA modules use or extend the same models, methods or views, also those
  that do not depend on this one? Search their code for the model's name, `_inherit` and the external IDs of the views. Name each
  module and what this change means for it. When there is none, say so.

## Build

- A rule that must always hold sits on the model that owns the data, in one method that every path uses: a database
  constraint when it can be one, else `@api.constrains`, else a check in the method that performs the action. Never only
  in a view, an onchange or a controller.
- Method names say what happens in the business (`action_put_on_hold`), not how (`action_set_flag`).

## Tests

- Each rule that must always hold: at least one test per path that differs (a user, the portal, an import, several
  records together).

## Review

- Do the spec, labels, messages and code use the client's words, and one word for one thing?
- Does a new model or state repeat one that Odoo, an OCA module or the client already has?
- Can any path go around a rule that must always hold?
