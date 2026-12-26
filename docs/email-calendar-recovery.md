# Email calendar extraction recovery

Model-only calendar extraction creates events or does nothing. Changes to
existing events still require an explicit user action or a provenance-bound
structured calendar invitation.

The scheduled email SQLite store records a proposal before any event creation.
Each event has a stable application-generated UID. Successful events are
settled individually. A known pre-commit database failure is retried at most
three total attempts with backoff; the original email is not sent to a model again.
Retry work resumes on the next authorized poll while automatic calendar
extraction remains enabled.

Settlement runs only inside an email poll pass admitted for the mailbox
owner. The pass records the owner's account generation before inference;
persisting a proposal and every claim, dispatch and settle step re-check that
the same account is still active and still owns the mailbox. Account
deletion waits for admitted passes before purging, and rename moves pending
obligations with the account (see `docs/account-deletion-recovery.md`). A
proposal admitted for a deleted account is never settled for a same-named
account created later.

An interrupted or ambiguous operation is reconciled by its durable local
event UID. A matching local event is never created again. If the event cannot
be found, or the bounded recovery attempts are exhausted, the extraction
requires manual recovery rather than repeating an uncertain side effect.

For CalDAV-backed calendars, the locally committed event retains its
`caldav_sync_pending` state until remote synchronization succeeds. The
write-back path checks the stable UID and requests a non-overwriting create
when the remote reports it absent. An ambiguous lookup is not evidence that
the event is missing. Provider-specific behavior is not an exactly-once
guarantee.

## Manual recovery

If a scheduled extraction reports events requiring manual recovery:

1. Review the original email and the calendar as the affected account owner.
   Verify the event's title, time, and source. If the calendar is CalDAV-backed,
   synchronize and check the remote calendar before creating anything.
2. If the event already exists, do not create another one. If it is definitely
   missing and still desired, create it manually in the correct calendar.
   Correct an invalid proposal manually rather than replaying model output.
3. Preserve the settlement record. The task's **Clear cache** action removes
   legacy derived extraction cache rows, not durable settlement records.
   This prevents a cache reset from repeating a previously attempted effect.

For restricted operator diagnostics, the `email_calendar_extractions` table
in the configured scheduled-email SQLite database contains owner-scoped
`settlement_state` and `settlement_json` fields. Treat its contents as private
email/calendar data. `pending` denotes outstanding work, `settled` denotes
completed or no-op extraction, and `recovery_required` denotes at least one
terminal or ambiguous outcome requiring review. An entry's stable UID and
state can be used to correlate the application event and logs. Do not delete
or rewrite the ledger to force a retry. Normal account deletion purges these
records with the other email caches.
