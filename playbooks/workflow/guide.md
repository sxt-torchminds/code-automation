# Category guide: workflow

A business process inside Odoo: a record goes through states, and people with different roles move it on (request, approve,
refuse, return), with reminders and escalations. Not a workflow: one more check or field on a step that exists (category
enhancement).

## Settle in the design (analyse)

- Does it exist already? Standard Odoo has approval of purchase orders by amount, leaves (`hr_holidays`) and expenses
  (`hr_expense`). OCA `base_tier_validation` gives approval levels that people configure themselves, when the client runs
  that repository (rules/oca.md). The app `approvals` is Odoo Enterprise. Build your own only when none fits, and say why.
- A table of all transitions in the spec, one line each: from, to, who may do it, the condition, what else happens (activity,
  message, another record). What is not in the table is refused. Every state has a way out or is named as final.
- The other ways, each a line of that table: refuse (is a reason required? may the requester correct it and submit again?),
  return, cancel (until when, by whom, what happens to what was created), reset to draft (which approval data is cleared).
- Who approves: a group, a person named on the record, or levels by amount? May people approve their own request, also an
  administrator? What is an own request: who created it, or for whom it is?
- Approval by amount: which total (with or without tax), in which currency, and does an amount of exactly the limit need
  approval? Does a higher amount after an approval need a new one? Amounts are compared after rounding to the currency.
- The approver is away, has left, or nobody has the role: a substitute, a second group, or an escalation? To whom?
- Several companies: who approves for which company?
- What may still be changed in each state, and by whom? Does a change after approval cancel the approval?
- Reminders and escalations: after how many days, counted from which moment, how often, to whom, and when do they stop?
- Who is told about each decision, and how (email, or only a line in the history)? Approval too, not only refusal: the
  requester waits for both.
- Who must not be told? The followers of a record get every message with the subtype `mail.mt_comment`, and a customer is often
  one of them. Name the receivers of each message; "the followers" is an answer only when a customer may read it.
- Who may still write a message on the record in each state? With standard rights only who may change the record can, so after
  submitting the requester cannot even answer a question of the approver.
- Records that exist already: which state do they get?

## Build

- `state`: a `Selection` with `required=True, default="draft", readonly=True, copy=False, tracking=True, index=True`, on a
  model with `mail.thread` and `mail.activity.mixin`. Who and when (`approved_by_id`, `approved_date`) are `readonly` and
  `copy=False` too.
- **One method per transition** (`action_submit`, `action_approve` ...). A button is only a way to call it: everybody can call
  it through the API, for any record. So each method checks, in this order: access to the records
  (`check_access_rights` and `check_access_rule` in 16.0, `check_access` in 20.0), the state, the person. Then it writes.
- **Protect the state itself.** `readonly=True` works on the screen only: whoever may write the record can set `state` through
  the API or an import, back to draft too, and do an action twice. So:
  - `write()` refuses `state` and the approval fields unless `self.env.su`. `create()` checks the records after `super()`, not
    `vals`: a `default_state` in the context is not in `vals`.
  - The transition methods write with `self.sudo()` after their checks, with a comment that says why. The message still names the
    real user. Never use a context key for this: the caller sends the context.
  - The fields the approval depends on (amount, requester, company) cannot be changed any more in the states the spec says.
- A standard document (an order) that needs one more approval: standard code writes its `state` without `sudo()`, so leave that
  field alone. Keep the approval in fields of its own, protected as above, and refuse the confirmed state without it in
  `@api.constrains("state")`: that covers every way.
- Compare amounts with `currency.compare_amounts(amount, limit) > 0`, after converting both to that currency, and never with `>`
  or `==`: a sum of floats that shows 500.00 can be a little more, and then asks for an approval that nobody expects. One method
  answers "does this need an approval?", and the button, the check in Python and the scheduled action all call it.
- Own request: compare with the requester field and with `create_uid`, in Python.
- Rights: one group per role, the higher one with `implied_ids` of the lower. Access rights and record rules per role: own
  records for requesters, the company's for approvers, a company rule for everybody. Changes only in the states that allow it
  (a domain on `state`). No deleting after draft: `@api.ondelete(at_uninstall=False)`.
- Buttons in the `<header>`, shown by state and group, and `<field name="state" widget="statusbar" readonly="1"/>` without
  `clickable`. A kanban view by state gets `records_draggable="0"`.
- Refuse with a reason: a small wizard that calls `action_refuse(reason)`. The method itself refuses an empty reason.
- What an approval creates (an order, an entry) is created in the same method, after the state. A second call then stops at the
  state, also when two people click at the same moment: Odoo repeats the second one with the new state. Create it with
  `clean_context(self.env.context)` (from `odoo.tools`), or a `default_*` key of the caller's screen ends up in it.
- Who has to act gets an activity: `activity_schedule` with an activity type of this module, `activity_feedback` when it is
  done, `activity_unlink` when it is no longer needed. In 16.0 and 20.0 two others can close or delete the approver's task:
  - Who created it. So schedule it as the system user, with a comment that says why:
    `record.with_user(SUPERUSER_ID).activity_schedule(...)` (`from odoo import SUPERUSER_ID`). With `sudo()` the requester stays
    its creator. For feedback and unlink the `sudo()` record is right.
  - Everybody who may write the record. When somebody else than the approvers may do that while it waits, override `write` and
    `unlink` of `mail.activity`: for activities of this module's type, only the assigned user and `self.env.su` may go on. Read
    type and user with `sudo()`, and leave every other activity type alone.
- The members of a group: `group.users` (16.0), `group.all_user_ids` (20.0; `user_ids` leaves out who has it through another
  group, `all_user_ids` has archived users too). Take only active users of the record's company. Nobody there: refuse to submit
  and say so.
- Messages by people who may only read the record, when the spec wants them: `_mail_post_access = "read"` on the model in
  20.0. Not in 16.0: there it also lets every reader close and delete the activities of others. In 16.0 override
  `_get_mail_message_access` (return `"read"` for the operation `create` on this model) and `_get_mail_thread_data` (set
  `canPostOnReadonly`, which shows the buttons), both with `super()` for the rest.
- Tell people about a decision or a reminder with `message_notify(partner_ids=..., subject=..., body=...)`: it reaches only these
  partners. It does not show in the history, so write the decision there with `_message_log(body=...)`, an internal note that is
  sent to nobody. `message_post` with `mail.mt_comment` also goes to every follower, the customer too: use it only when the spec
  wants that.
- A date with a time in an email or message: `format_datetime(value, tz=user.tz)` with the user who receives it. Without `tz` a
  scheduled action uses the time zone of OdooBot, or UTC. One message per time zone when the receivers differ.
- Reminders: an `ir.cron` in `data/` (`noupdate="1"`, `state` code, `model._cron_<what>()`); in 16.0 also `numbercall` -1 and
  `doall` False, fields that 20.0 does not have. Safe when run twice: the record keeps the date of its last reminder and of its
  escalation, the search asks for them, and a new submit clears them. The number of days is a system parameter, not a number in
  the code. One failing record does not stop the others: `savepoint`, and a line in the log.
- Rules of the process belong in Python, not in automation rules (`base.automation`) or server actions, which people can switch
  off. Use those only for what the spec wants people to adjust themselves.
- A process already in use: a migration script gives existing records their state. A state added to a standard field:
  `selection_add` with `ondelete`.

## Tests

- One test per line of the transition table: the new state, who and when, the activity, the message.
- Each transition from a wrong state, and by each role that may not: no group, another company, the requester. Always with
  `with_user(...)`: the administrator of a test passes every check. Call `self.env.invalidate_all()` before, or values already
  read hide a missing right.
- Around the buttons, as the API can, also as approver: `write({"state": ...})` forward and back to draft, `create` with a state,
  `with_context(default_state=...)`, the approval fields. All are refused. A copy starts in draft without approval data.
- The same action twice: refused, and nothing is created twice. Several records at once.
- The requester, another user who may read the record, and one who may write it but is not the approver, cannot close
  (`action_feedback`), change (`write`) or delete (`unlink`) the approver's activity, with `with_user(...)`.
- Who may write a message in each state can, and nobody else (`message_post` with `with_user(...)`).
- Each decision reaches the people the spec names: look at the partners of the message, for approval too.
- Nobody else gets it: with a customer and another user as followers of the record, do every transition and the reminder, and
  compare the receivers (`mail.notification` of the new messages) with the list in the spec.
- Amounts: just below the limit, the limit itself, just above it, and a sum of lines that floats do not add up exactly (0.1 and
  0.2 against 0.3). After an approval: the same amount again, and one cent more.
- Refuse, return, cancel and reset: old approval data and activities are gone, and submitting again works.
- The scheduled action, with `freeze_time` (`from freezegun import freeze_time`): nothing before the limit, one after it, still
  one when it runs again, none after the decision. Call the method, not the `ir.cron` record. A method that uses
  `_commit_progress` (20.0) cannot be called in a test, which must not commit: run it as `with self.registry_test_mode():
  self.env.ref("<cron>").method_direct_trigger()`.
- A time in a reminder: give the receiver a time zone far from UTC, and a moment that falls on another day there.
- Nobody can approve: the message says so.
- List in your report what a person must check: the emails, and the buttons as each role sees them.

## Review

- Compare the transition table with the code, line by line, in both directions: is there a way to a state that the table does
  not name?
- Is every check of the person and the record done before the first `sudo()`, is none only in a view, and does none trust a
  context key?
- Can a record get stuck: a state nobody can leave, an approver who does not exist?
- Can a reminder go out twice or for ever?
- Does the requester hear about every decision, and see who refused, and why?
- Who receives each message? Follow every `message_post`, `message_notify` and mail template to its receivers: can a follower,
  such as the customer, get something that is meant for colleagues?
- Is every amount compared with `compare_amounts`, through one method, and is the limit itself on the side the spec says?
- Can anybody but the approver remove the approver's activity, also who may write the record? Is every
  `activity_schedule` for another person done as the system user?
- Do filters, reports and other modules that use the state know the new ones?
