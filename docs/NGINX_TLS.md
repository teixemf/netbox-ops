# Update the local Nginx certificate on RHEL 9

Use **5 · Update TLS** in the root TUI for a planned rotation while the
local NetBox status API still responds. Keep a separate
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
- Use literal DNS names in `server_name`. Every name, including a short
  alias, must work with SNI and the HTTP Host header. A wildcard certificate
  can cover matching DNS names. Wildcard directives, regular expressions and
  catch-all names in the Nginx configuration require manual review.
  For a mismatch, compare the reported name with the subject alternative
  names (SANs) on the indicated current or proposed certificate.
- Use dedicated absolute certificate and key paths under /etc/pki, /etc/nginx
  or /etc/ssl. Use real root-controlled directories and regular, singly linked
  root-owned files. The existing key must be 0600. Check that no other
  service uses these paths. The tool cannot detect external consumers.
- Each local HTTPS endpoint must serve the configured leaf and return HTTP
  200 with a NetBox version from `/api/status/` without credentials or
  redirects. An expired certificate, missing issuer or untrusted CA can
  still allow recovery. In that case the tool compares the local leaf's
  SHA-256 fingerprint with the peer **before** sending the status request.
  Review the affected names. This establishes the previous service state
  but does not establish trust. The exception applies only to baseline and
  recovery. New certificates always require normal hostname, validity,
  crypto policy and system trust checks.

## Import and review

Open the action once to create the private inbox on a supported installation.
The tool decodes the inbox before checking Nginx. If the inbox is empty,
unrecognised or damaged, press Enter to retry or Esc to return. Copy from
a protected source, using a fresh filename for each input. For example,
to import one bundle after opening the action with sudo, use your normal account.

~~~sh
cp /secure/renewal.p12 "$HOME/netbox-ops-certificates/renewal.p12"
sudo netbox-ops
~~~

On opening the action and on retry, netbox-ops automatically sets the inbox to 0700 and its regular files to 0600 before reading their contents. Copy files with their default permissions. Use only files owned by the inbox account, without symbolic or hard links. Permission changes persist even if you cancel.

The sudo invoking account owns the 0700 inbox in its home. Direct root sessions retain the root inbox. A directory created in the current session is removed only after authorized successful cleanup if empty. Existing directories are preserved.

Use the same procedure for individual leaf, intermediate and key files.
Use simple ASCII names containing letters, digits, dot, plus, underscore or
hyphen. Never put passwords in commands. Keep a protected copy elsewhere.

1. Select **5**. The tool detects PEM or DER X.509, RSA and EC private keys,
   and PKCS#12 by content. ZIP (stored or deflated), tar.gz/tgz and single
   gzip are supported. Use regular files, safe relative archive names and
   no nested archives. Stay within 64 files, 64 objects, 64 entries per
   archive and 4 MiB total before and after expansion, including tar overhead.
2. Supply PEM/CRT/CER/CERT certificates, KEY/PEM keys or PFX/P12 bundles.
   Extract password-protected ZIP files manually in a private directory.
   Enter passwords only at the masked filename prompt (printable ASCII).
   Retry or press Esc to cancel. Re-export damaged or incompatible inputs.
   Cleanup keeps all PFX/P12 bundles, including those with an empty
   password, encrypted keys and archives containing them. Review lists
   used files that will be kept separately from unused inputs.
   It uses available intermediates, removes duplicates and omits the root.
   It never installs roots or fetches missing intermediates.
3. For a renewal without a matching supplied key the tool checks the
   installed key. A match keeps that file and its inode unchanged. A new
   private key is installed **unencrypted**, root:root 0600, so Nginx can
   reload unattended. The public chain is root:root 0644, leaf first.
   Select a fingerprint if multiple pairs qualify. If the local and served
   chains already match and trusted HTTPS and the API pass, the tool
   reports no changes and leaves all inputs in place.
4. Press Enter to propose cleanup or type **KEEP**. Review the current and
   new certificates, covered names and exact deletion list. Days remaining
   are informational. Press **D** for paths, chain, fingerprints, modes,
   backup location and reload details. Esc cancels before activation.
5. Type **TLS** only if the preview is correct. The tool rechecks the plan
   under lock and verifies the backup before replacing files. It applies
   restorecon, tests the configuration, reloads only Nginx and checks active
   state, served chain and fingerprint, trusted HTTPS and NetBox status for
   every name. Configuration files stay unchanged.
6. Follow the task counts and status rows. Scroll using arrows or Page
   Up/Down. Q and cancellation keys cannot interrupt the running worker.
   After completion Tab switches between tasks and result, D opens details
   and Enter, Esc or Space returns to the main menu.

## Recovery

Backups default to /var/lib/netbox-ops/backups/certificates/ under the
configured backup directory. Each attempt uses a new private directory.
Its manifest.json maps numbered 0600 copies of the previous certificate,
key and configuration to paths, checksums, modes, ownership, modification
times and extended attributes. Keep backups private and manage retention
separately.

On activation failure the tool restores the original files with their
metadata, reloads and verifies the previous endpoint. A restored result still means activation failed.
A previously untrusted baseline remains untrusted. If recovery is incomplete,
do not retry. Use the displayed backup path and manifest for manual recovery.
This requires immediate inspection of the saved files, labels, Nginx journal,
configuration test and served certificate. Escalate to the system
administrator before another rotation. Replacement is atomic per file.
A crash or power loss between replacements can require manual recovery.

A temporary file cleanup warning is separate from the activation or
recovery result. Check protected `.netbox-tls-*` directories beside the
target files. Treat any residual private keys as sensitive.

Inbox cleanup only follows verified activation. Unrelated files and archives
containing unused files stay in the inbox. If cleanup reports a problem,
inspect remaining files (including hidden .cleanup- entries) and audit
access. Do not repeat activation just to remove files. Unlinking files
does not guarantee secure erasure.
