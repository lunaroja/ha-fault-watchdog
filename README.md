# Home Assistant Fault Watchdog

Monitor failures, try a configured recovery, and verify the result. Add a fault by declaring a rule, including for an integration from another repository. The separate Notifier blueprint delivers pending notices using actions and conditions you choose.

## Install

Requires Home Assistant 2026.10.4 or later.

- **Home Assistant 2026.11 or later:** Open **Settings → Marketplace → Add from link**, enter `https://github.com/lunaroja/ha-fault-watchdog`, and install a release.
- **Home Assistant 2026.10:** Add the same URL to HACS as a custom repository of type **Integration**.
- **Manual installation:** From a [published release](https://github.com/lunaroja/ha-fault-watchdog/releases/latest), copy `custom_components/fault_watchdog` into your Home Assistant configuration directory under `custom_components/`.

Put the [example rules](examples/rules.yaml) in `watchdog_rules.yaml`, replace the example entities and config-entry ID, and include it in `configuration.yaml`:

```yaml
fault_watchdog: !include watchdog_rules.yaml
```

Run Home Assistant's configuration check, then restart Core. Run `fault_watchdog.status` in Developer Tools to inspect a rule after its startup grace period and first sample. Rules are re-read on restart.

Ring starts as a notification-only check. YoLink can be observed with recovery disabled. To enable recovery, confirm that the selected entry is the intended native YoLink entry, the sensor group represents the outage, and both WAN probes report as expected. Review the existing automation for that entry so only one policy owns automatic reloads.

### Set up the notifier

[Import the Notifier blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Flunaroja%2Fha-fault-watchdog%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Ffault_watchdog%2Fnotifier.yaml), or copy [notifier.yaml](blueprints/automation/fault_watchdog/notifier.yaml) to `blueprints/automation/fault_watchdog/notifier.yaml` in your Home Assistant config directory. Create one automation from the blueprint and select the notification actions. Add any time, presence, or quiet-hours conditions in the blueprint. For example, the delivery action can use `{{ notice.title }}` and `{{ notice.message }}` and, for the mobile app, set `data.tag` to `{{ notice.tag }}` to replace a previous notice. The blueprint polls once per minute and records handoff after the action sequence succeeds.

### Add another fault

Each rule needs a stable ID, a title, and a Home Assistant `fault` template. It must return a real Boolean or `none`. Use `true` for a fault, `false` for proven health, and `none` for insufficient evidence. Templates can read native entities, source timestamps or attributes. To watch an event-driven integration, expose its last useful event through its event entity or a native trigger-based template sensor. For APIs and actions that return information, configure an optional read-only `probe`; its response is available in the template as `probe`.

- `variables` holds reusable inputs. Use `interval_seconds`, `fault_seconds`, and `healthy_seconds` to establish cadence and qualification.
- `recovery` selects a fixed Home Assistant action or script, static data, and a scope shared by rules that can affect the same underlying resource. It requires an independent `verify` template. Use `when` for prerequisites such as strong WAN evidence or an idle device. Recovery defaults to disabled and one attempt per incident. A startup window further limits actions to that window and to one dispatch per Core session for that rule.
- `notification` is optional. Configure a message, optional recovery message, and optional repeat delay in seconds. The notifier handles delivery conditions and routing independently of the recovery decision.

See the [architecture and failure semantics](docs/architecture.md), including how retries, permissions, and restarting interact. The templates in the examples can be adapted using [Home Assistant templating](https://www.home-assistant.io/docs/templating/) and [action response data](https://www.home-assistant.io/docs/automation/action/#action-response-data).

### Restart attribution

Set `restart_audit: true` under `fault_watchdog:` to enable the optional audit.
It records Core lifecycle events and uses bounded Supervisor evidence when
available. Without that evidence, a cause may be unknown. The private journal
retains recent classified startup reports and administrator-supplied restart
reasons. Raw Supervisor logs are kept out of the journal.

The administrator actions are `fault_watchdog.restart_current`,
`fault_watchdog.restart_pending`, `fault_watchdog.restart_history`, and
`fault_watchdog.restart`. Supply a short `reason` and optionally a `source`
to the restart action. It records the request before calling Core's native
restart action. Notification conditions and delivery stay in local automations.

If upgrading from a separate `restart_audit` integration, remove its YAML
configuration when enabling the Watchdog audit and update callers to the actions
above. The audit reuses the existing local journal, including recorded requests.

## Develop

Run `python3.14 -m pip install -r requirements_test.txt` and `python3.14 -m pytest -q`. Tests run against Home Assistant Core 2026.10.4 with synthetic entities and services. Licensed under [MIT](LICENSE).

For an existing domain-specific monitor, define a scheduled action under
`jobs` and move its old timer after validating the new job. Domain callbacks
can opt into a bounded next-check delay. Configure `routes` and call
`fault_watchdog.deliver` to reuse one statically chosen notification transport.
See [migration and error handling](docs/architecture.md#migrating-a-specialist-monitor).
