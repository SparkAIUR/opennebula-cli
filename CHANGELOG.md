# Changelog

## 7.4.2.post1

- Add optional `opennebula-cli[mcp]` extra (`mcp`, `httpx`, `uvicorn`) and `opennebula-mcp`
  entrypoint while keeping base `one` and `OneClient` free of MCP runtime dependencies.
- Add shared background MCP daemon (`src/opennebula_cli/mcp/`) with primary `0600` Unix domain
  socket IPC (`<= 100` bytes `sun_path` guard) and automatic `127.0.0.1:0` TCP fallback, protected
  on every route by a `0600` cryptographically random Bearer token (`daemon.json`).
- Add `flock`-serialized stdio shim auto-spawn, version-mismatch replacement (refusing when busy),
  short-TTL read cache with mutation invalidation, per-session `PolicyTransport` isolation, and
  idle auto-exit when clients, active ops, and active leases are all zero.
- Add thread-safe SQLite WAL state store (`state.db` at `0600`) for atomic resource leases,
  async operation tracking, immutable `0600` pre-mutation configuration snapshots, and
  secret-redacted audit logging.
- Expose 18 hybrid MCP tools (reads, leases/snapshots, guarded VM/template/host mutations, async
  op status/wait, and `catalog_search`/`catalog_run`) plus 4 MCP resources (`one://hosts`,
  `one://vms`, `one://leases`, `one://ops`), optional Orca `--body-file` notifications, and
  `daemon`/`status`/`stop`/`doctor`/`version` subcommands.

## 7.4.2

- Target OpenNebula 7.4.2 EE with the 7.4 profile and retain 7.0.x compatibility.
- Fix whole-VM restore to send the upstream defaults for the recovery point
  and all backed-up disks. Explicit increment and disk selection are unavailable
  on the 7.0 and 7.4 profiles.
- Fix raw XML-RPC error handling when OpenNebula includes a resource ID and
  replication index. Failed mutations surface an `ApiFault` instead of appearing
  to succeed.
- Normalize empty image templates so raw XML-RPC image lists and lookups work.
- Record the previously unpublished 7.4.1 image restore wire findings.
- Make `image restore` unavailable on the 7.0 and 7.4 profiles until OpenNebula
  can guarantee the recovery point. The CLI and SDK reject the command before
  contacting the server.
- Add `one --version` / `-V` and `one<resource> --version` / `-V` eager flags
  while keeping `one version` unchanged.
- Normalize `decimal.Decimal`, `Enum`, `datetime`/`date`, `Path`, `bytes`,
  XML-RPC `DateTime`/`Binary`, and dataclasses across all renderers and
  `--value` / `--select` / `--filter` selection paths, fixing PyONE `--full`
  JSON/YAML/table serialization crashes.
- Fix `is_powered_off()` so `one vm poweroff --wait` and `poweroff-hard --wait`
  wait for steady `POWEROFF/LCM_INIT` instead of returning prematurely on
  `SHUTDOWN_POWEROFF` or treating `FAILED`/`DONE` as success; add `fail_predicate`
  abort and last-state timeout details to `wait_for()`.
- Add unified duration `--timeout` parsing (`s`/`m`/`h`) and `--wait` support
  across `vm resume`, `vm reboot`, `vm reboot-hard`, `vm undeploy`, `vm terminate`,
  `vm suspend`, `vm stop`, `vm migrate` (including `--poff`/`--poff-hard`),
  `vm resize`, and `template instantiate`.
- Add fail-fast `validate_vm_wait_states()` on `one vm wait` (rejecting LCM
  states passed to `--state` such as `--state RUNNING` with actionable hints).
- Map authoritative OpenNebula 7.4.2 state/type enums for hosts, images
  (including `BACKUP` and `FILESYSTEM`), datastores (including `BACKUP`), and
  virtual networks, and extract `Vm.host` / `Vm.host_id` from the latest
  `HISTORY_RECORDS.HISTORY` entry.
- Add `list_full()` and server-side pool scoping (`--scope`, `--filter-flag`,
  `--user-id`, `--start-id`, `--end-id`, `--state`, `--all-states`/`--include-done`)
  on list commands, emit `<RESOURCE_POOL><RESOURCE>` under
  `--official-schema --output xml`, and ignore missing nested keys in `--filter`.
- Promote `vm {resize,updateconf,migrate,update,undeploy,terminate,suspend,stop}`
  and `template update` to typed commands with full `--help`, fix Rich markup
  stripping in `official.py`, and render catalog-backed usage/arguments/options
  for remaining official parity commands.
- Fix `one.vm.updateconf` to pass explicit `update_type` (`1` merge / `0` replace),
  add `--set`, `--merge`/`--patch`/`--replace`, `--dry-run`, `--diff`, stdin
  (`-`), destructive-wipe guards, and client-side vector merging on
  `template update`.
- Unify global display-option hoisting across `one` and `one<resource>`, add
  misplaced global-option hints, print `--debug` tracebacks to stderr, and add
  `cli_version`, `git_hash`, and `--check-services` to `one doctor`.

## 7.4.1 - Unreleased

- Reviewed upstream `release-7.4.1` at `108d8922c2073b0950281bc3f8ed86782e527fff`.
- Fixed `image restore` to send the required datastore ID and restore-options
  template. Both `--datastore` and `-d` accept numeric IDs. The official
  `--no-nic`, `--no-ip`, `--name`, `--increment`, and `--disk-id` options are forwarded.
- Invalid or missing datastore IDs fail before submitting a restore request.
- Added local wire contracts for 7.4.0/7.4.1 through PyONE, raw XML-RPC, and
  automatic routing, including authorization and VM-group errors without replay.
- Retained the 7.0 profile and PyONE `>=7.3.80,<7.5`; `7.3.80` is still the latest
  published PyONE version at the time of this audit.

No live 7.4.1 validation or package publication was performed. See
`docs/upstream-compatibility.mdx` for the source comparison and remaining gates.

## 7.4.0 - 2026-08-11

This release targets OpenNebula 7.4.x while retaining the shipped 7.0.x compatibility profile.

### Added

- authenticated server-version negotiation and independently shipped 7.0/7.4 command profiles
- pre-I/O PyONE/raw routing with a no-replay mutation contract
- OpenNebula 7.4 VM exec, exec retry/cancel, and VM-group membership operations
- cluster optimization-plan operations and group VLAN rules
- OneFlow scheduled-action deletion with escaped role paths
- OneForm driver, provider, and provision REST services and compatibility wrappers
- guarded previews for `oneprovider-template` and `oneprovision-template`; stock 7.4 lacks their server routes
- invocation-scoped `--context`, fail-closed `--require-context`, and `--backend`
- context mutation-deny policy, `--password-stdin`, `doctor`, and `capabilities`
- JSON Lines, compact JSON, `--value`, `--select`, `--filter`, `--sort`, and `--no-header`
- lossless `--full` and upstream-shaped `--official-schema` inspection

### Changed

- PyONE compatibility is pinned to `>=7.3.80,<7.5`.
- all raw XML-RPC calls preserve the complete `one.*` namespace and structured faults
- raw XML pool/object responses are materialized consistently; raw output retains literal server text
- normalized state models retain both labels and numeric IDs; unknown IDs remain visible
- OneFlow service and role views expose normalized states, numeric IDs, node membership, and the complete official document
- OneForm models extract provider/provision identity from official nested documents and preserve provision state labels plus IDs
- datastore models retain total, free, and used capacity plus permissions and membership fields
- `host flush` uses the official disable-and-reschedule composite instead of nonexistent `one.host.flush`
- machine renderers bypass terminal wrapping and state/context commands honor machine output modes
- batch mutations report partial failures with non-zero exits

### Validation

- OpenNebula 7.4.0 DR: authenticated read-only list/show/full checks passed through PyONE 7.3.80 and raw XML-RPC; OneFlow list plus service/role state pairs passed
- OpenNebula 7.0.2 local protocol contract: PyONE and raw compatibility profiles passed
- generated bindings from the OpenNebula 7.4 source schema passed the focused transport/service matrix
- OneForm routes, redirect rejection, credential scoping, and preview isolation passed against a local REST fixture

No production mutation was performed. OneForm was not configured in DR, and new 7.4 mutations were validated through exact-signature, policy, partial-failure, and no-replay contract tests rather than against DR.

## 7.0.2 development baseline (unpublished)

- Added workflow template and VM initialization automation.
- Added local state locks and stored context management.
- Extended typed recovery and operational inspection surfaces.
