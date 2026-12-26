# oci-a1-watch

Retries Oracle Cloud Always Free launches (an AMD Micro VM and an Arm A1 Flex VM) from a
GitHub Actions schedule until Oracle has capacity. Each run tries for about 8 minutes and
logs every attempt. The workflow runs every 10 minutes.

When a server launches, the workflow opens an issue that mentions the repository owner
(GitHub emails that) and the script sends a phone alert through ntfy. When both servers
exist, the workflow disables itself.

The code needs these repository secrets: `OCI_CONFIG`, `OCI_KEY`, `WATCH_CONFIG`,
`USER_DATA`, `SSH_PUB`. They hold the Oracle login of a limited user, the target
definitions, the first-boot script for the new VMs and the SSH public key.

GitHub disables scheduled workflows in a public repository after 60 days without
repository activity.
