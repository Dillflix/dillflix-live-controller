# Optional Prime network acquisition

Requires Prime Player API 12, Android VPN bridge, operator-provisioned OpenVPN for Android profiles/service credentials, consent and confirmed app routing. Prime Player 0.1.0a47 allows configured profiles on their first request without a manual qualification sequence. Disabled by default. This controller never installs VPN software, receives credentials, sends ADB input, or lets a chooser model invent network routes.

Use the player's [versioned signed bundle and provisioning command](https://github.com/Dillflix/dillflix-prime-player/blob/main/docs/vpn-provisioning.md)
for new, additional, or wiped sticks. Builds and signing run in CI. Keep a pinned
bundle and reusable profile recipe; pairing, profile UUIDs, consent and app routing
belong to each device installation. Each controller instance must use its own
player socket/state directory. Reprovisioning does not restore old network
contexts or automatically enable this policy. Pause controller automation during
installation and restore consent and app routing after a wipe.

## Configure in Settings

Open Settings / VPN location policies. Refresh the player inventory, add Toronto
and Montreal, and list permitted team cities for each. Enable fallback and save.
Policy edits use device revisions, idempotent commands, undo, configuration
export/import, and the persistent database. No Compose configuration is required.
A saved UI policy overrides the legacy environment policy file, including when
explicitly disabled. Installations without a UI policy retain legacy behaviour.

Toronto might permit Toronto, Hamilton and Ottawa; Montreal might permit Montreal.
Matching uses either team's structured city, normalizing accents, case and spaces.
It never guesses from the title, venue or team name. Missing cities permit only
current and direct. The current network is always tried first, even without a
matching city policy. On failure, try matching VPN locations in UI order, then
direct. Direct is always allowed. Already checked targets are skipped.

## Rank servers within a location

You can configure up to 32 location rules. Each player supports up to 32
profiles in total. Give every server a distinct profile ID in the player provisioning recipe. Keep
the original ID for the existing server. For each additional server, use the same
country, province and city as its location and the provider's actual server
hostname. Provision the complete recipe on each TV separately. Check the
per-profile routing for Prime Video and the VPN bridge on each TV. Refresh VPN
locations for each stream and check the displayed availability.

Use the up and down arrows under **Server priority**, then **Save VPN policies**.
Ranks follow hostnames across streams even when local IDs and UUIDs differ. The
location order takes precedence over the server order. Unranked servers follow
ranked ones, original profile first and then by hostname. **Reset server order**
restores that default when saved. A working connection stays in use until a
permitted fallback. Editing ranks does not immediately connect to that server.

A missing ranked server stays in the shared order for other streams. A player
skips missing or unconfirmed profiles and duplicate hosts or UUIDs. Legacy city
rules infer the region from the original profile. Save the rule once with the
original profile present to keep the region if the original ID later disappears.
Legacy explicit route allowlists still permit only their exact target IDs.

A settled server-specific connection failure or missing profile can advance to
the next eligible server. Ambiguous dispatch, authentication, permission, runtime
and bridge failures do not authorize another switch. Video that plays a blackout
notice while reporting healthy playback needs separate evidence of a refusal.
The controller does not inspect video frames.

Fallback allows absent, unavailable, unentitled, or confirmed language-rejected
feeds. Upcoming feeds and unknown/parser/model/runtime errors do not trigger
switches. Each new server gets fresh search and broadcast selection. Providers and
entitlement are never copied from another network context. Acquisition diagnostics
retain matched cities, server history, skipped servers and per-target outcomes.

The default five-minute deadline and four-switch budget cover the entire request,
including direct fallback and retries across restarts. A lower-ranked server
may never be attempted within those limits. Successful playback stays on its current network. The controller uses
the player's `connectable` inventory field, which reflects enabled networking
and confirmed app routing. Legacy `qualified` history is not an activation gate.
For older players without `connectable`, their existing `qualified` requirement
still applies; update the player to allow first-use switching.

The controller first performs the usual same-network catalogue preflight. A configured fallback result allows a new durable playback intent with the acquisition deadline. The workflow searches the current verified network, then tries configured alternatives within its transition limit. Every actual change retires and restarts Prime through the player's managed operation. Catalogue and playback results must belong to the new session and network context. A lost transition response is inspected using the same recorded operation ID and deadline. Controller restart preserves attempted targets and the deadline. A planned replacement session is accepted only with matching completed-operation evidence.

Old network catalogue results and access exclusions expire or become invalid on network/policy changes. Acquisition does not mark a sporting event complete. Failure retains the watch plan. Pause, cancellation, manual input, and policy changes require settling submitted work; they never restore or disconnect a VPN automatically. Manual control remains unavailable while settlement is uncertain.

Enabling fallback authorizes playback interruption. No manual direct/VPN/direct
sequence is required before enabling it. Each actual switch verifies the bridge,
network and replacement Prime session before catalogue or playback work resumes.
First-use eligibility does not claim successful regional playback or entitlement.
Ranking existing profiles needs no bridge reinstall. Adding new servers
requires importing those profiles on each device.

## Coordinated contract tests

On Linux with both feature branches checked out, install the player without device extras into the controller test environment and run `PRIME_CONTRACT_REQUIRED=1 python -m pytest -q`. That flag fails collection if the coordinated player is absent; the real Unix service, ownership, and HTTP client are exercised with a controlled runtime boundary. Private cross-repository checkout requires a separately configured read credential in CI. During branch development a dedicated `ci/network-integration` branch carries an exact source snapshot solely for that combined run; it is not a production dependency or a merge target.

## Unavailable but entitled live feeds

A positively matched LIVE + ENTITLED feed marked UNAVAILABLE may be selected for
one fresh playback trial after language and route checks. Equivalent available
feeds are preferred. Catalogue readiness permits an attempt; only the player's
verified live outcome establishes playback. A definitive refusal or settled
failure records the attempt and continues the permitted location plan. Uncertain
outcomes do not authorize another launch or a VPN switch. Failed trial evidence
and visited locations survive controller restart. No fallback marks the event ended.
