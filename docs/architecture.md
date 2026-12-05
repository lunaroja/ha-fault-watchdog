# Architecture

Fault Watchdog uses one Home Assistant integration for rule execution and one optional native automation blueprint for delivery. The integration imports no device-specific code. Ring and YoLink are example rule files. Other integrations can expose an entity or a read-only service response, use ordinary Home Assistant scripts as adapters, or provide a recovery action with their own safety checks.

## Data flow

```text
Entities / HA templates / optional response action
             ↓
Rule evaluation → fault / healthy / unknown
             ↓
Timing and incident state → reserve a permitted recovery → execute configured action
             ↑                                              ↓
             └──────────── independent verification next sample
             ↓
Admin-only pending notices → Notifier conditions → HA action → durable receipt
```

One bounded scheduler dispatches at most one evaluation per rule. Rules choose their own intervals. Related actions share a scope, which reserves a resource during dispatch and through the configured settling period. Unrelated rules keep sampling independently. Input conditions are sampled, so durations are measured from the first qualifying sample. Qualification starts fresh after a process restart. The startup grace period begins after Core reaches its started milestone and counts toward the optional startup recovery window.

The private journal stores the latest incident per rule, its attempt count, notification receipt, and any unresolved recovery reservation. It uses an atomic replacement with a synchronous durability check before dispatch. A timeout, exception, or crash after reservation leaves the action outcome uncertain. The scope stays blocked until the originating rule independently verifies health. If a rule was removed with an uncertain reservation, restore the rule and verify the underlying state before removing it again. If the file can't be read, setup fails. If a write fails, the watcher stops dispatching actions and notifications until the journal can be read and written on restart. All status and notification actions require administrator access or a Home Assistant system automation.

A recovery response only starts the verification delay. Once that delay elapses a rule needs both a healthy fault result and true independent verification to close an incident that had a recovery attempt. Unknown evidence preserves an active incident and suppresses routine notices until there is a fresh, conclusive sample. For a partially recovered device, shape the rule so it returns fault while evidence establishes continued failure, and unknown while the device is still starting. Use a native Repairs notification for authentication or hardware work that requires a person.

## Integration contract

| Input | Behavior |
| --- | --- |
| `fault` and `recovery.verify` | HA templates returning Boolean or `none`. Missing data should normally evaluate as `none`. The Ring recipe explicitly treats a lack of valid reports as the monitored fault. |
| `probe` | Optional action with response data and a timeout. Prefer a bounded, read-only action. Declare the actual source time in the evidence when freshness matters. |
| `recovery.action`, `data`, `scope`, `when` | Explicit administrator configuration. Recheck the fault and guard just before dispatch. Actions and recipients are never resolved from probe results. |
| `notification` | Static public-facing title/message from private administrator configuration. No probe response, tokens, integration entry data, or raw logs enter the journal or notification. |
| `pending_notifications` and `acknowledge_notification` | Pull-based delivery allows quiet hours to defer a notice without losing it or creating a replay backlog. A receipt is tied to the current incident ID. |

A successful silent recovery creates no push unless a fault notification was already delivered and a recovery message is configured. A transport error leaves the notice due. A crash between handoff and acknowledgement can redeliver it. Configure a stable tag where the destination supports replacement. Use one notifier automation per installation to keep delivery serialized. Acknowledgement means an action accepted the message.

An in-Core watcher depends on a running Core. Use Home Assistant OS Supervisor watchdogs for app liveness, and an independent uptime monitor if an alert during a full Core outage is required. Multi-step actuator recovery belongs in a configured script or the owning integration, which must preserve physical/manual ownership and repeat checks immediately before a disruptive step.

## Rollout and compatibility

Start in observation mode with existing alerting and recovery owners in place. Run the example regression tests before moving a rule onto the Home Assistant host. Compare timeline and state with the existing observer, including one startup or replay of a known fault. Enable an automatic action only after verifying its exact target and postcondition. To roll back, remove the new notifier, restore prior rules and restart with the new watcher rules disabled or removed. Keep the journal when pausing the component so uncertainty and prior attempts are available on resumption.

Rule IDs are persistent identities. Reuse an ID for timing and wording changes, and choose a new ID for a different fault or resource. The local journal's version is independent of the integration version. Unknown journal versions fail closed.

## Migrating a specialist monitor

Prefer a declarative rule with a read-only probe for new faults. A monitor
that already owns a domain-specific lifecycle can instead expose one guarded
Home Assistant action and let `jobs` own its cadence. Use this for such cases
as backup mount retries or a firmware episode that must retain its durable
attempt marker. A job has an explicit action, fixed input, interval, and
optional startup delay and a `when` template. Use that guard to honor a disabled automation before invoking it. An adaptive job may return `next_check_seconds`
between 5 and 86400. Failed callbacks use the configured default interval.
Only the result code, timestamp and selected delay are exposed. The callback
keeps its own prerequisite, retry, and idempotency checks because a timeout can
leave the underlying action in an uncertain state.

Configure `routes` to map stable identifiers to native `notify.*` or
`persistent_notification.create/dismiss` actions. `fault_watchdog.deliver`
is admin-only and forwards to a configured route using the selected payload.
It awaits delivery so callers can keep existing receipt and cooldown logic.
It is a bridge for migration and event-driven policies; declarative watcher
rules use the durable incident and Notifier blueprint path where possible.
