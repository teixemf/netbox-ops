# Credential delivery for native NetBox

NetBox Ops discovers the effective NetBox web and RQ systemd units. It checks the Python executable, service account, working directory, credential delivery, and PostgreSQL identity before a reviewed operation can use Django. NetBox loads its normal configuration in its own virtualenv. Review the CLI plan or the TUI plan details for verified capabilities and blockers.

Keep the application source, virtualenv executables, and their parent directories root-controlled and free of group or other write permissions. When unpacking the official source archive as root, use a `022` umask with `tar --no-same-owner --no-same-permissions`. Keep the separate media and other service-writable data directories under their normal service ownership.

## Compatibility

This matrix describes the supported execution paths and their prerequisites. A mechanism listed in a unit is only detected until runtime verification succeeds. PostgreSQL backup and media coverage are independent of application credentials.

| Credential delivery | Discovery | DB and media backup | Staged DB restore | Plugin upgrade | Core upgrade | Combined upgrade |
| --- | --- | --- | --- | --- | --- | --- |
| Direct settings in `configuration.py` | Runtime check | Independent | Runtime check | Runtime check | Target rehearsal | Target rehearsal |
| Application-managed `load_dotenv()`, `dotenv_values()`, or another in-process loader | Runtime check | Independent | Runtime check | Runtime check | Target rehearsal | Target rehearsal |
| systemd `Environment` and `EnvironmentFile` | Effective configuration and runtime check | Independent | Stopped-service replay | Stopped-service replay | Target rehearsal | Target rehearsal |
| File-backed systemd `LoadCredential` | Native delivery check | Independent | Native delivery | Native delivery | Target rehearsal | Target rehearsal |
| File-backed systemd `LoadCredentialEncrypted` | Native delivery check | Independent | Native delivery | Native delivery | Target rehearsal | Target rehearsal |
| Hybrid configuration | Verify all required inputs | Independent | Verify all required inputs | Verify all required inputs | Target rehearsal | Target rehearsal |
| Explicit `upgrade.migration_environment` | Separate approval binding | Independent | Uses service context | Uses approved override | Blocked | Blocked |

The VM fixtures exercise real NetBox and systemd on Ubuntu 24.04 and Rocky Linux 9 when run in CI. The Ubuntu hybrid scenario carries a declared `python-dotenv` dependency through a combined upgrade and virtualenv rebuild. Rocky runs its native checks with SELinux Enforcing. Host-bound encrypted credentials have a separate capability check. A TPM2-bound host needs a compatible TPM2 and the same binding policy available during maintenance. The current VM fixtures provision no TPM2 device. Consult the CI results for the exact revision before treating a provider and distribution combination as verified.

## Credential sources

- **Application-managed.** A credential set directly in `configuration.py` stays in NetBox. `load_dotenv("/etc/netbox/settings.env")` can set variables during configuration initialization. With `dotenv_values("/etc/netbox/settings.env")`, NetBox can use the returned mapping directly. Keep the loader installed in NetBox's virtualenv and list it in `local_requirements.txt` if it is needed after a core upgrade. A file such as `root:netbox 0640` is suitable when the verified service account can traverse its parent directories and read it.
- **Environment files.** Use native systemd declarations such as `EnvironmentFile=/etc/netbox/secrets.env` and `EnvironmentFile=-/etc/netbox/optional.env`. Use regular files in root-controlled directories. A private file can be `root:root 0600`. Later files override earlier values and `UnsetEnvironment` applies last. NetBox Ops parses systemd's literal syntax and compares selected initial values when writers are running. Python's later environment changes are evaluated in the application.
- **Native credential files.** Use `LoadCredential=NETBOX_DB_PASSWORD:/etc/netbox/credentials/db_password` or `LoadCredentialEncrypted=NETBOX_DB_PASSWORD:/etc/netbox/credentials/db_password.cred` in the required units. Read the file relative to `os.environ["CREDENTIALS_DIRECTORY"]` in NetBox. Use unique IDs and absolute regular root-controlled source files. Upstream systemd introduced `LoadCredential` in 247 and encrypted delivery in 250. Distribution backports and the host's actual ability to start a transient service determine availability. Maintenance creates a fresh credential directory via systemd for each command.
- **Hybrid.** Keep each existing source in place. For example, the database password can come from an environment file while the Django key is application-managed and a plugin reads a file delivered by systemd.

By default, the only application variables injected from the unit are `NETBOX_DB_PASSWORD`, `NETBOX_SECRET_KEY` and `NETBOX_REDIS_PASSWORD`. If a configuration or plugin needs an additional variable supplied by systemd, list its **name** in the root-managed NetBox Ops configuration:

```json
{
  "upgrade": {
    "application_environment_allow": ["NETBOX_PLUGIN_TOKEN"]
  }
}
```

This list governs service replay. The existing [explicit migration override](NETBOX_UPGRADE.md#optional-migration-credentials) keeps its own three-name allowlist, private source format, setup command and plugin-only restriction. Executable search, interpreter and settings selectors, shell, linker, Git, pip and other administrative controls are excluded from application injection.

## Preflight, rotation and recovery

- Web and RQ must agree on the selected environment values and native credential mappings. Restart both writers after coordinated credential rotation and rediscover the plan. Run `systemctl daemon-reload` when you have changed a unit or drop-in. A file replacement or permission change can invalidate approval even when its content is unchanged.
- NetBox Ops binds reviewed revisions and keyed application evidence to the plan. Application-managed loaders are verified by initializing fresh runtimes. Values held only in an already running Python process or in an opaque provider outside the checked Django settings cannot be independently inventoried from a running worker. Use normal service restarts to apply rotations for those providers.
- Core upgrades use the pinned official `upgrade.sh`. NetBox Ops rehearses the target code and offline wheel set at the expected paths in a private read-only mount namespace. The protected configuration is mounted from the original file. Declare application dependencies in NetBox's `local_requirements.txt` so they survive a rebuild. A target whose Django dispatch pattern has yet to be reviewed, or whose local files cannot be reproduced safely in the rehearsal, blocks before downtime.
- Upgrades still require the initial HTTP health check while web and RQ are running. Credential replay lets the Django steps proceed with the writers stopped afterwards. A staged restore can verify its database with both writers already stopped. Static collection supports the standard local Django static storage and NetBox layout.
- PostgreSQL must allow the NetBox role to connect to the temporary `nbo_stage_` database using its normal authentication method. If `pg_hba.conf` limits the role to the production database name, make a narrowly scoped exception for staged validation before attempting a restore. Keep the existing authentication method and address restrictions.
- Configuration or environment overrides that change the Python execution boundary, inline `SetCredential`, imported credentials, sockets, implicit credential lookup, credential source symlinks, wildcard environment paths and unsupported unit namespaces need manual review. Service runtime probes report only the observed compatibility and fixed diagnostics.
- Automated plugin changes also require the enabled plugin list to be statically identifiable and each enabled plugin to map reliably to a distribution. Runtime checks confirm that the approved list matches Django.
- Ordinary backups cover the configured PostgreSQL database and media. Keep credential sources outside the media directory. The private pre-upgrade recovery point also retains its existing configuration snapshots, which can contain inline secrets. Preserve external environment files, application dotenv files, native credential sources, unit drop-ins and the host or TPM2 material needed for encrypted credentials independently. A database/media archive alone is insufficient to reconstruct the installation.
- The private NetBox Ops approval key is created in its existing root-only state directory at installation or the first privileged automatic review. A rotated or unavailable key invalidates the plan. The key is independent of the application's credentials and the explicit migration override key.
- Preserve the pending marker and the protected recovery point if maintenance fails. Verify current credential availability independently before restarting NetBox. Follow the [upgrade recovery instructions](NETBOX_UPGRADE.md#execution-and-recovery).
