# Demo security boundary

For local, synthetic incidents only. Keep all listeners on loopback. Do not expose demo users, self-registration, metrics or a Compose stack to the public internet. The public repository contains no operational credentials; passwords in fixtures and Compose defaults are disposable examples, not secrets.

- `lab.py` starts with local defaults. The optional custom profile can send prompts, retrieved text, logs, tool parameters and history to providers. Redaction is heuristic. Use no company data, raw customer tickets or secrets. Never commit .env, data, reports or traces.
- Roles and tenant filters protect selected operations; knowledge and telemetry are shared. Demo accounts are listed for convenience. This is not an identity provider or a tenant security boundary.
- Only enable trusted local MCP processes. Tool metadata and a subprocess environment allowlist do not constitute OS isolation. Health probes are limited; do not expand network permissions for a demo.
- Keep approvals enabled. Approve only a specific synthetic write after reviewing parameters. Logs and model output are untrusted input; a valid reference or hash is not proof of correctness.
- For a security concern, contact the repository owner privately with version and minimal synthetic reproduction. Do not post credentials, real logs or personal data in a public issue.
