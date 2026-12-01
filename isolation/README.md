# Optional Unix tenant isolation

This module installs root-owned helpers for the Claude and Codex Telegram bridges. It is **off by default**. Installing it does not move accounts or enable isolation for any chat. Only `BRIDGE_ISOLATION=on` together with `ISOLATED_TENANTS=<comma-separated Telegram IDs>` in each bridge's service environment selects tenants.

## Threat model

1. The security boundary between ordinary tenants is the Linux UID and private `0700` home.
2. A tenant cannot read another tenant's home or the bridge's private control files.
3. The bridge user is trusted to administer tenants; a compromised bridge can call the root helpers.
4. Owner and admin agents with broad sudo are fully trusted and can read every tenant's data.
5. `tenant-run` accepts only validated IDs, a bounded environment, and installed commands or tools.
6. The firewall denies tenant traffic to loopback, LAN, tailnet and link-local ranges by group ID.
7. The firewall is an egress control; it does not isolate processes sharing a UID.
8. Optional `hidepid=2` hides other users' process listings; it does not replace UID isolation.
9. The loop image and project quotas bound disk usage; `--image-size none` has no disk quota.
10. Local backups protect against accidental deletion, not disk failure or a malicious root user.

## Requirements and quick start

Supported target: Debian or Ubuntu with systemd, Python 3.10+, sudo/visudo, ACL, nftables, and, for the default disk image, `quota` and `e2fsprogs`. Run as root for a live install. The bridge user must already exist and have a dedicated, nonprivileged primary or selected bridge group. The installer can install missing packages unless `--no-packages` is set. Network access is needed only for package or optional Codex CLI installation.

```bash
# Review the staged tree without root or system changes.
./isolation/install_isolation.sh --bridge-user bridge --bridge-group bridge \
  --claude-bridge /path/to/claude-bridge --codex-bot /path/to/codex-bot \
  --destdir /tmp/isolation-stage

# On the target server, after reviewing the options and existing mounts:
sudo ./isolation/install_isolation.sh --bridge-user bridge \
  --claude-bridge /path/to/claude-bridge --codex-bot /path/to/codex-bot --yes
sudo ./isolation/install_isolation.sh --bridge-user bridge \
  --claude-bridge /path/to/claude-bridge --codex-bot /path/to/codex-bot --check
```

Use the actual service account and repository paths. The installer does not edit either bridge repository or its environment. Put `BRIDGE_ISOLATION=on` and `ISOLATED_TENANTS=<id,...>` in each bridge's environment, and restart the bridges using their documented safe restart procedure. A selected tenant fails closed if provisioning or launch fails. Unlisted chats keep their original account paths and runtime. For bridge units that use sudo, `NoNewPrivileges=true` must not be set. Check that the selected unit can invoke the helpers with `sudo -n` before enabling a tenant.

## Options

| Option | Default | Effect |
|---|---|---|
| `--bridge-user USER` | required | Unix account running the bridges; used in sudoers and tenant exchange ACLs |
| `--bridge-group GROUP` | user's primary group | Nonprivileged group for `.exchange/` |
| `--tenants-root PATH` | `/srv/ai-tenants` | Absolute tenant home root |
| `--claude-bridge DIR` | none | Copy Claude MCP scripts and tools from this checkout |
| `--codex-bot DIR` | none | Copy Codex MCP scripts from this checkout |
| `--relay-source DIR` | none | Copy relay code into `/opt/telegram-ai/relay` and prepare its private venv on a live install |
| `--relay-service-user USER` | `telegram-relay` | Existing relay service user; use the bridge user for delegation into bridge queues |
| `--image-size 20G\|none` | `20G` | Sparse ext4 loop image at `/var/lib/telegram-ai/tenants.img`, or plain directory |
| `--disk-quota-gb N` | `4` | Per-tenant hard project block quota with the image; soft quota is 7/8 of this |
| `--inodes N` | `1000000` | Per-tenant hard inode quota; soft quota is 4/5 of this |
| `--memory-max SIZE` | `3G` | Per-tenant slice and process memory ceiling |
| `--tenants-memory-max SIZE` | `7G` | Combined tenant slice memory ceiling |
| `--admin-ids IDS` | none | Comma separated Telegram ids that get an administrator tenant (passwordless sudo, outside the firewall group; see below) |
| `--hidepid` | off | Add a `procview` group and mount `/proc` with `hidepid=2` |
| `--install-clis` | off | Copy the installed `claude` CLI to `/opt/claude/bin` and install `@openai/codex` via npm under `/opt/codex` |
| `--no-packages` | off | Require dependencies to be installed already |
| `--dry-run` | off | Show planned file changes without changing the system |
| `--destdir DIR` | none | Render into DIR only, without root, mounts, packages, users or services |
| `--check` | off | Report installed file differences and exit nonzero on differences |
| `--yes` | off | Skip the live install confirmation prompt |

The CLIs must exist at `/opt/claude/bin/claude` and `/opt/codex/bin/codex` before selected tenant turns start. With `--install-clis` omitted, provide them separately as root-owned executable files. Auto-update inside tenant accounts is disabled; update these copies as the server owner. The mount root must be empty for a new image. An existing `tenants.conf` is preserved, and only missing keys are appended; inspect existing values before using different options. A loop image is not resized by a repeated install.

## Layout and roles

```text
/srv/ai-tenants/<id>/          tenant UID, private home
  .auth/                       credentials
  .claude-bridge/              Claude config and sessions
  .codex-bridge/               Codex config and sessions
  .claude-delegate/            delegate config
  .codex-delegate/             delegate config
  .private/                    tenant private files
  .exchange/{inbox,outbox,queue,result}/  shared only with the bridge
  workspace/                   shared project working directory
/var/lib/telegram-ai/tenants/  root-owned provision records
/var/backups/ai-tenants/daily/ local tenant archives
```

`tenant-provision` creates a locked Unix account with no privileged groups for each selected Telegram ID. Ordinary tenant delegates use the same UID and separate CLI config. The bridge's service user needs only the two narrow sudoers entries installed here.
`tenant-provision lock <id>` expires an account while keeping its home and data; `tenant-provision unlock <id>` clears only that expiry and leaves password login disabled.
When a person is added again after removal without data erasure, unlock their existing tenant before `ensure` so the same UID and home are reused. `ensure` never unlocks an expired account.

**Administrator tenants.** `--admin-ids ID,ID` (stored as `ADMIN_IDS` in the root-owned `tenants.conf`, which only root can edit, so a compromised bridge cannot promote anybody) lists people who are trusted with the server itself. Their tenant has the same layout and is still a separate Unix user, but `tenant-provision` gives that user passwordless sudo through a `visudo`-checked `/etc/sudoers.d/94-tenant-admin-<user>` entry, puts it in the `aitenants-admin` group (not covered by the firewall table) and `tenant-run` starts its processes without `no_new_privs` (otherwise sudo would not work), with `sudo` on `PATH`, in the larger `ai-admins.slice`. **An administrator is root-equivalent**: isolation between administrators and from the server does not exist by design; this role is for the owner and co-administrators and nobody else. Administrators can also be granted and revoked at run time with `tenant-role grant|revoke <id>` (the bridge calls it through a narrow sudoers rule when the owner presses a button; ids listed in `ADMIN_IDS` can never be revoked this way). The run-time list lives in the root-owned `ADMINS_FILE` (default `/etc/telegram-ai/admins`), which the bridge cannot write. Granting re-groups the tenant's home to the administrator group without following links, revoking returns the person to a member with all data kept. **Trade-off:** because the bridge can now ask for the role, a compromised bridge process can make someone an administrator; members cannot reach the bridge except through the strict file exchange. `ADMIN_DISK_QUOTA_KB` (default: same as `DISK_QUOTA_KB`) gives administrators a larger disk quota. A directory containing a `.nobackup` file is skipped by the daily backup (use it for code checkouts). Removing an id from `ADMIN_IDS` and running `tenant-provision ensure` removes the sudoers entry again; `tenant-run` refuses a tenant whose sudoers entry does not match its role. The separate delegate user of an administrator stays an ordinary tenant. For administrators `workspace/` and `.private/` are kept at mode 0750 (members: 0700): the service account reaches code placed there through the administrator group or an ACL entry, and a chmod 0700 on every `ensure` would zero the ACL mask and cut that access off.

With the image, ext4 project ID equals the tenant UID. `tenant-provision ensure` sets the project ID and inheritance on the tree, then applies block and inode limits. It refuses to provision if the required mount is absent. The root-owned `ai-tenants.slice` and per-tenant slice drop-ins limit memory, CPU and tasks; `tenant-run` also starts each process in a scope with `MemoryMax`. These are per-process and per-tenant ceilings, not fair scheduling guarantees. On systems where AppArmor blocks unprivileged user namespaces, Codex's `bwrap` sandbox may not work; the UID remains the separation boundary.

The firewall service applies its own `inet ai_tenants` table. It permits internet destinations and the local DNS stub, while rejecting private and local destinations. Confirm that this matches the site's network policy before enabling tenant turns. `ALLOW_LOOPBACK_TCP` in `tenants.conf` allows selected loopback TCP ports if needed. `--hidepid` changes host-wide `/proc` visibility and grants the bridge user `procview` membership.

## Migration, backups, rollback

### Relay instance queues

The optional relay unit template is `isolation/systemd/telegram-ai-relay.service.example`. With `JARVIS_RELAY_ROOT=/var/lib/telegram-ai/relay`, the relay runs as the configured `RELAY_SERVICE_USER` (default `telegram-relay`) and uses `<root>/<instance>/{ask_queue,ask_result,tool_queue,tool_result,tool_context,xask_queue,xask_result,xask_reset,personas,uploads}`. Uploaded attachments and files created through `create_file` are stored in the instance's `uploads/` leaf; artifact registrations remain private in `<root>/_state/`. Keep `Group=telegram-relay`; set `SupplementaryGroups=` for other required groups. Each instance directory and leaf is owned by its tenant user, group `telegram-relay`, mode `2770`. The root is `root:telegram-relay` mode `0751`: tenants can traverse a known instance name but cannot list the root. Its parent `/var/lib/telegram-ai` must be mode `0711` so the service user and tenants can traverse it; the installer sets and checks that mode. `relay-instance ensure` grants a default named-user ACL on the ten leaves so tenants can read files newly created by the relay. The tenant must not join the relay group. `_state/` and `_config/` belong only to the configured service user, group `telegram-relay`, mode `0700`. Unit and watcher umasks are `0007`; watcher result writes must retain group read/write access for the relay. The relay opens queue directories without following symbolic links, accepts only regular queue files of at most 8 MiB, and routes by the authenticated token's instance, never by a field in a queue file.

Run `relay-instance ensure-bridge` to create `<JARVIS_RELAY_ROOT>/_bridge/{claude,codex}/{queue,result,final}`. The command is idempotent and checks owner, group, mode and symbolic links. All directories belong to `RELAY_SERVICE_USER:telegram-relay` with mode `2770`; `_bridge`, `_config` and `_state` are reserved names and cannot be instance IDs. Register each bridge with the absolute `delegate_dir` for its `_bridge/<name>` directory. The bridge reads `queue`, writes acknowledgements to `result/<uuid>.json`, and copies each final answer to `final/<uuid>.json`; both files need mode `0660`. The relay writes requests with mode `0660` and reads final files only within `final`, without following the final file's symbolic link and with a 1 MiB limit. The bridge service account must have access to the shared group; add the shared paths to `ReadWritePaths=` when `ProtectSystem=strict` is used.

The isolation installer stages or installs the relay group, root directories, `relay-instance` helper and its narrow sudoers entry. With the default service user it creates the `telegram-relay` account; with a different `--relay-service-user` it requires an existing account, adds it to the `telegram-relay` group, and assigns `_state/` and `_config/` to it. It does **not** enable or start the example unit. Pass `--relay-source /path/to/telegram-ai-core` to copy `cmd_queue.py`, `registry.py` and `requirements.txt` into root-owned `/opt/telegram-ai/relay` and create its own venv on a live install; repeated runs update the copy and dependencies. Staging copies the code but does not create a venv because venv paths are not relocatable. The example unit runs this copy from a root-owned location. Call `relay-instance ensure <instance> <tenant-id>` for each registered instance; use `status` to verify. `remove` only accepts completely empty queues. The helper validates tenant identity, UID range and group membership against root-owned `tenants.conf`. The watcher configuration for each tenant must point to its own instance leaf paths; switching the watcher units is a separate step.

Migration checklist for an existing single-user relay (perform in a maintenance window, with a verified backup):

1. Record the current relay and watcher unit settings, instance-to-tenant mapping, `JARVIS_STATE_DIR`, `TELEGRAM_AI_CONFIG_DIR`, worker token environment files, and Claude watcher session directory (`JARVIS_ASK_DIR` or its default). Stop intake, wait for all ask, xask and tool calls to finish, then stop relay and watcher units. Preserve the entire old config, state and session directories in a root-only backup. Do not infer an instance from a queue file's JSON; if queues are not empty, resume the old units and drain them first.
2. Stage the isolation installer and review its output. At deployment, install its root-side files and create the relay account or select the existing bridge service user, and create root directories. Verify that `/var/lib/telegram-ai` is `0711`. Run `relay-instance ensure <instance> <tenant-id>` once per instance, then `status`. Keep the original state and config intact.
3. Copy `relay-tokens.json`, `relay-owners.json`, `relay-bridge-tokens.json` (if present), and `registry.json` from the old config directory into `<root>/_config/`. Set owner `RELAY_SERVICE_USER:telegram-relay` and mode `0600` for token files and registry. Update the registry's relay path, config and state entries to the new locations before starting the new relay. Copy old `relay_state/` and `artifacts/` into `<root>/_state/relay_state/` and `<root>/_state/artifacts/`, owner `RELAY_SERVICE_USER:telegram-relay`, directories `0700`, files `0600`. This retains request ownership records and uploaded artifact registrations. The eight old queue directories must be empty; do not bulk-copy them.
4. For each ClaudeAsk instance, copy `.session_key_<instance>` and `ask_sessions_<instance>.enc` from the old watcher session directory to `<root>/<instance>/ask_result/`. Preserve bytes, set owner to that instance's tenant user, group `telegram-relay`, and mode `0640` for the key and `0660` for the encrypted map. In the follow-up watcher change, set its `JARVIS_ASK_DIR` to that directory and keep those modes on rewrites. CodexAsk's own session store remains with its tenant watcher; its `xask_reset` leaf must be configured in that watcher.

For editable personas, pass `--old-persona-dir` to the ClaudeAsk or CodexAsk session migration tool. Its dry run includes only `<instance>.md` and `.lang/<instance>.*`; `--execute` copies them to `<root>/<instance>/personas/` with tenant ownership, group `telegram-relay`, files `0660` and `.lang` `2770`. Existing files require `--force`. Shipped templates remain in the product code directory.
5. Place each worker's plaintext relay token environment file in its tenant's private configuration, readable only by that tenant. Configure the new relay unit with `JARVIS_RELAY_ROOT`, `TELEGRAM_AI_CONFIG_DIR`, and `UMask=0007`; configure each watcher with only its own instance queue paths and `UMask=0007`. Check token and owner maps with the relay's `--check-config` while pointed at the **copied** config. Start the relay and watcher units only after the watcher path and session changes have landed. Verify `/whoami`, an ask/result round trip, reset, and a tool call for each instance.

Rollback: stop the new relay and watcher units, restore their old unit settings and the original config, state and session directories from the backup, then restart the old units. Do not merge per-instance queue files into the old shared queue while requests are active; drain or archive them first. Leave the new root, account and backup in place until the old flow is verified. With `JARVIS_RELAY_ROOT` unset, this core retains the original queue path behavior.

For an existing chat, run `m1-migrate-tenant` as root with `--bridge-user USER`, `--claude-bridge DIR`, `--codex-bot DIR`, and, if different, `--tenants-root PATH`. Its `plan <id>` is read-only; then run `backup <id>`, `copy <id> --yes`, and `verify <id>`. `--legacy-home PATH` sets the old workspace path and project slug; it defaults to the bridge user's home. `--project NAME` copies one project directory from the old Claude account. The migration copies old data and does not delete it. Do this before adding the ID to `ISOLATED_TENANTS`. Back up and verify application state before switching live chats.

To roll a chat back, remove its ID from `ISOLATED_TENANTS` in both bridges and restart them safely. Once no tenant processes are running, `m1-migrate-tenant rollback <id> --yes` copies newer sessions, logins and Codex state back to the old accounts after making a safety archive. The old accounts and tenant tree remain. To remove installed wiring after all isolated chats are disabled:

```bash
sudo ./isolation/uninstall_isolation.sh --yes
```

Uninstall leaves tenant users, homes, the loop image, mount and fstab entries, quotas, configuration and backups untouched. Remove those manually only after verifying copies. The daily backup timer writes seven compressed local snapshots per tenant under `/var/backups/ai-tenants/daily/`, excluding caches and `.exchange/`. Send copies to external storage yourself if disk loss must be covered.

## Erasing a removed tenant

After the bridge removes a person and runs `tenant-provision lock <id>`, the root-only `tenant-erase <id>` helper can finish removal. It refuses an administrator ID until the role is revoked, an active account, and a missing, linked, incorrectly owned, or misplaced home. It stops the tenant processes, writes and verifies one final archive of the main and optional delegate homes at `/var/backups/ai-tenants/deleted/<id>-<UTC timestamp>.tar.gz`, then empties the homes and removes that ID's daily snapshots. After the data is safe, it removes the tenant's Unix users, quotas, slice, and empty home directories. Final archives are retained for 30 days by the daily backup job. To restore, extract the archive with `tar -xzf <archive>` into a safe working directory, then run `tenant-provision ensure <id>` before putting the desired files back in the corresponding homes.
