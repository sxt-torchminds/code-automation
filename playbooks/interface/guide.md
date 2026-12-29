# Category guide: interface

A repeated exchange of data with another system: Odoo sends, fetches or receives messages (JSON, XML, files), when something
happens or on a schedule. Not an interface: data loaded once, for example when a client starts with Odoo (category
conversion). When the work is only that, say so in your questions instead of designing an interface.

## Settle in the design (analyse)

- Is code needed at all? A partner that can call Odoo may use its own API: `/json/2/<model>/<method>` with an API key (20.0),
  `/jsonrpc` or `/xmlrpc/2/object` (16.0). OCA has `queue_job` for jobs with retries and `fastapi` or `base_rest` for services,
  when the client runs those repositories (rules/oca.md).
- For each message: direction, who starts it, event or schedule, how many a day, format, encoding, and a sample of the message
  and of every answer. Without a sample or a description of the partner's API, ask for one: never invent it.
- A field table per message: their field, our model and field, required or not, conversion (units, decimals, currency, codes,
  date and time zone).
- Identity: which key do both sides know a record by, and where is the other side's key stored? Which system owns which field,
  and who wins when both changed it?
- The same message again, or an older one after a newer one: which ID and which version or time recognises that? What about a
  change for a record that is not there, and a deletion?
- For each kind of error (no connection, timeout, refused, broken answer, one bad row among good ones): try again or not, how
  often, how long in between, and who is told at the end? Is a message with one bad row taken in part or not at all?
- After a timeout nobody knows whether the partner took the message. Does it recognise the same message ID?
- Authentication, who hands out the credentials, the partner's test address. As which Odoo user do incoming messages work, in
  which company, with which rights?
- What may be kept in the log (personal data), and how long?

## Build

- **A message is a record** (a model of this module): direction, kind, message ID, the record it is about, content, state
  (`pending`, `done`, `failed`), attempts, next attempt, last error. The business event only creates it, in the same
  transaction. A job sends it. Never call the partner in `create`, `write`, a compute or a button: the user waits, and a
  rollback cannot take back what was sent.
- The job: `queue_job` when the client has it (`with_delay`, `RetryableJobError`, `max_retries`, `identity_key`). Otherwise an
  `ir.cron` (16.0: with `numbercall` -1 and `doall` False, fields that 20.0 does not have) that takes a few due messages, each
  in its own `savepoint`, and calls `_trigger()` on itself for the rest. 20.0: `_commit_progress(1)` after each message. 16.0
  has no such commit: a crash can send the last batch again, so keep it small.
- **A partner that hangs must not end the job.** Odoo stops a job after 120 seconds (default) and takes back what it wrote:
  the attempts are not counted, and nobody is ever told. So one run takes no new message after about 60 seconds.
- **Every message can arrive twice.** Outgoing: the message ID is made once, with the record, and is the same in every attempt.
  Incoming: a unique constraint on the partner's message ID; the same ID gets the same answer and has no second effect. An
  older version than the stored one is skipped and noted. A route that catches errors itself needs one `savepoint` around
  storing and applying: when only the stored message is left, the partner's next try looks like a repetition and is lost.
- One method makes all calls: `requests` with a `timeout` for connecting and reading, always, and with TLS verification.
- Try again after no connection, timeout, 429 and 5xx, with a growing wait and a limit, then `failed`. Another 4xx or a wrong
  content is `failed` at once. Status 200 is not yet success: check that the answer can be read and says what it should.
- Credentials and address are settings that only administrators see (`groups="base.group_system"`, `password="True"` in the
  view), read with `sudo()`. Never in code, data files, tests, an address, the log or an error text: a `requests` exception
  names the full address. Not set: nothing is sent, and the message says why.
- `data/neutralize.sql` empties address and credentials, so that a test copy of the database never reaches the partner.
- Incoming: a thin controller that authenticates, reads, stores the message and answers; the work is a method of the model.
  - A route for plain JSON is `type="http"`, `methods=["POST"]`, `csrf=False`, with `request.get_json_data()` and
    `request.make_json_response(data, status=...)`. `type="json"` (16.0) and `type="jsonrpc"` (20.0) are JSON-RPC: their own
    envelope, and status 200 for errors too.
  - 20.0: `auth="bearer"` with a `bearer_scope` of its own. A key fits only the scope it was made for, and the screen offers
    only `rpc`: add yours with `selection_add` (and `ondelete`) to the field `scope` of `res.users.apikeys.description`, or
    nobody can make a key for the route. Tests with `_generate` do not notice that. Keys of internal users end after 90 days:
    `api_key_duration` on the group of the technical user allows more. The release notes say who renews the key.
  - 16.0 has no `bearer`: `auth="public"`, then `request.env["res.users.apikeys"]._check_credentials(scope=..., key=...)` gives
    the user of an API key. A key from the preferences has no scope, so it opens Odoo's own API too.
  - A signature instead of a key: `hmac` over `request.httprequest.get_data()`, compared with `consteq`.
  - Then work as that one technical user (16.0: `request.update_env(user=uid)`), who is in a group of its own with only the
    rights this route needs, not in the group of the people. No `sudo()` for everything.
  - Answers: 200 also for a repeated message, 400 cannot be read, 401 not authenticated, 422 wrong content with the list of
    problems, 5xx only when the partner should send it again. No traceback and no internal text.
- A list of rows: each row in its own `savepoint`, the bad ones with their reason in the message and in the answer.
- Values: dates and times in ISO 8601 with the time zone (Odoo stores UTC), amounts rounded by their currency, XML read with
  `resolve_entities=False`.
- A change that came from the partner does not send itself back.
- People: list and form of the messages with a filter for failed ones, for one group. "Send again" on a failed one, with its
  check in Python. The responsible person is told once, when a message fails for good. `@api.autovacuum` deletes old ones.

## Tests

- **No test reaches a real system**, and the Gate 2 sandbox has no internet. A stand-in answers for the partner, on the level of
  `requests`, so that address, headers, timeout and reading are tested too: `MockHTTPClient` from `odoo.tests.common` (20.0),
  `patch("requests.Session.request")` (16.0). Addresses end in `example.com`; a test makes its key while it runs.
- Contract: a record with the sample's values gives exactly the sample message; every sample answer is understood.
- Success, refusal (4xx), 503, timeout and a broken answer (200 with HTML, a missing field): state, attempts, next attempt, and
  no second try where none is allowed. At the limit: `failed`, and one person told once. "Send again" works.
- 20.0: a test must not commit, so a job with `_commit_progress` runs the way the scheduler does: `with
  self.registry_test_mode(): self.env.ref("<cron>").method_direct_trigger()`, then `self.env.invalidate_all()`. In 16.0
  call its method.
- A partner that hangs: the run stops taking messages in time, and the rest is still sent. An unexpected error in a route: the
  answer is 5xx, nothing is kept, and the partner's next try has its effect.
- Repetition: the job twice sends once; an attempt after a timeout has the same message ID; the same incoming message twice has
  one effect and the same answer; an older one after a newer one changes nothing.
- One bad row among good ones: the good ones are there, the bad one is named with its reason.
- 20.0: the scope of the route is among the choices of a new API key, and the technical user may make one that lasts.
- Incoming, with `HttpCase` and `url_open`: no key, wrong key, unreadable content, unknown record, a user without rights. Nothing
  is stored or changed.
- Every call has a timeout. The key is in no message, error or log (`assertLogs`). Without an address nothing is sent.
- List in your report what only the real partner can show: connection, certificate, its test system.

## Review

- Compare the field table and the samples with the code, field by field.
- Can a message get lost, or stay `pending` for ever, without a person knowing? Can one be sent or booked twice?
- Is there a call without a timeout, or one inside a transaction of a user?
- Could a credential or personal data appear in a log, an error, a chatter message or an answer?
- What can somebody do who knows the address of a route, but has no key? And one with a key: more than the spec allows?
- Does the error text help a person to repair it, and where do they see it?
