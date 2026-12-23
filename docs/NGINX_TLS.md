# Update the local Nginx certificate on RHEL 9

Use **5 · Update TLS** in the root TUI for a planned rotation while the
existing certificate and NetBox HTTPS endpoint still work. Keep a separate
administrative session open. Do not edit the inbox, Nginx configuration or
target files concurrently. The netbox-ops operation lock coordinates tool
operations only.

## Check the deployment

- Use the standard root master, nginx.service, /usr/sbin/nginx and
  /etc/nginx/nginx.conf. OpenSSL, systemctl and restorecon must be available.
  Leave SELinux enforcing and the system crypto policy in place.
- Review `sudo nginx -T` locally. Treat its output as sensitive. The supported
  layout has one TLS server, one wildcard or loopback listener with a port
  and ssl, and a direct loopback HTTP proxy in `location /`. The
  [NetBox example](https://netboxlabs.com/docs/netbox/installation/5-http-server/)
  with `listen [::]:443 ssl ipv6only=off;`, a separate HTTP redirect and
  quoted cipher lists is supported. Multiple HTTPS sites, includes inside
  the TLS server, escaped directives and shared credentials require manual
  review. Keep working security settings in place.
- Use literal DNS names in `server_name`. A sole fully qualified name takes
  precedence over short aliases. If prompted, choose a configured name
  covered by both certificates or press Esc to cancel. The same name is
  used for certificate checks, SNI and HTTP Host through recovery.
- Use dedicated absolute certificate and key paths under /etc/pki, /etc/nginx
  or /etc/ssl. Use real root-controlled directories and regular, singly linked
  root-owned files. The existing key must be 0600. Check that no other
  service uses these paths. The tool cannot detect external consumers.
- Both the current and new chains must validate with existing host trust.
  The local listener must serve the configured leaf for its DNS name and
  return HTTP 200 with a NetBox version from /api/status/ without credentials
  or redirects. Resolve expired certificates or missing CA trust separately.

## Import and review

Open the action once to create the private inbox on a supported installation.
Copy from a protected source, using a fresh filename for each input. For example,
to import one bundle, run the following commands as an administrator.

~~~sh
sudo install -o root -g root -m 0600 /secure/renewal.p12 /var/lib/netbox-ops/certificates/renewal.p12
sudo netbox-ops
~~~

Use the same procedure for individual leaf, intermediate and key files.
Use simple ASCII names containing letters, digits, dot, plus, underscore or
hyphen. Never put passwords in commands. Keep a protected copy elsewhere.

1. Select **5**. The tool detects PEM or DER X.509, RSA and EC private keys,
   and PKCS#12 by content. ZIP (stored or deflated), tar.gz/tgz and single
   gzip are supported. Use regular files, safe relative archive names and
   no nested archives. Stay within 64 files, 64 objects, 64 entries per
   archive and 4 MiB total before and after expansion, including tar overhead.
2. Enter any requested password in the masked prompt (printable ASCII).
   Esc cancels. Re-export incompatible legacy bundles using approved modern
   algorithms. Supplied roots never become trusted. The tool matches public
   keys, orders intermediates and checks hostname, validity and trust.
   Separate ambiguous issuers before retrying.
3. Choose a fingerprint if multiple pairs qualify. Press Enter to allow
   cleanup or type **KEEP** to retain everything. Review the endpoint, paths,
   subjects, SANs, dates, SHA-256 fingerprints, backup and exact deletion
   list. **The installed key is unencrypted**, root:root 0600, so Nginx can
   reload unattended. The public chain is root:root 0644, leaf first.
4. Type **TLS** only if the preview is correct. The tool rechecks the plan
   under lock and verifies the backup before replacing either file. It
   applies restorecon, tests the configuration, reloads Nginx, checks active
   state and verifies the served fingerprint and API response over fresh
   trusted SNI connections. Configuration files stay unchanged.

## Recovery

Backups default to /var/lib/netbox-ops/backups/certificates/ under the
configured backup directory. Each attempt uses a new private directory.
Its manifest.json maps numbered 0600 copies of the previous certificate,
key and configuration to paths, checksums, modes, ownership, modification
times and extended attributes. Keep backups private and manage retention
separately.

On activation failure the tool restores the original files with their
metadata, reloads and verifies the previous endpoint. A rollback warning
requires immediate inspection of the saved files, labels, Nginx journal,
configuration test and served certificate. Escalate to the system
administrator before another rotation. Replacement is atomic per file.
A crash or power loss between replacements can require manual recovery.

Cleanup only follows verified activation. Unrelated files and archives
containing unused files stay in the inbox. If cleanup reports a problem,
inspect remaining files (including hidden .cleanup- entries) and audit
access. Do not repeat activation just to remove files. Unlinking files
does not guarantee secure erasure.
