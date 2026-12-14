# oracle-a1-grabber

Grabs Oracle Cloud Always Free Ampere A1 capacity for the `videobox` tenancy
(home region `eu-frankfurt-1`) and reports the public IP.

- Runs every 10 minutes on GitHub Actions (public repo, so minutes are free).
- Each run makes one launch attempt every 90 seconds for up to 8 minutes,
  rotating availability domains. 2 OCPU / 12 GB first, 1 OCPU / 6 GB after
  20 attempts.
- Hard stop on any 429; no retries in a tight loop.
- Always Free only: `VM.Standard.A1.Flex`, never a paid shape, never an upgrade.
- On success it opens an issue titled `A1 instance is RUNNING (<ip>)` and
  commits `state.json` with the IP.

Credentials live in repository secrets only: `OCI_PRIVATE_KEY`, `OCI_USER`,
`OCI_TENANCY`, `OCI_FINGERPRINT`, `OCI_REGION`, `OCI_IMAGE_ID`.
