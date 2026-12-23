# Public deployment security

Each organization runs its own ServeIt deployment, manages its own users, and
connects its own clusters. The controls below apply to that organization's
installation; a customer's deployment does not depend on the project author's
clusters or identity provider.

ServeIt workload users can create privileged GPU pods. Use dedicated worker
nodes or clusters for trusted users; an OpenShift namespace is not a
host-security boundary for these workloads. The deployment owner supplies the
public DNS name, TLS certificate, ingress and identity-provider settings.

## Authentication and request controls

- Put the launcher and every instance route behind the same authenticated
  ingress or identity-aware proxy, including `/mcp` and direct instance routes.
  Configure SSO and MFA at that gateway. The application still requires its
  own login/session or API key; it does not implement SSO or MFA itself.
- Configure gateway-level request rate limits, concurrent connection limits,
  body-size limits and abuse alerting. The application applies SQLite-backed
  client/account attempt limits, but its local limits are not shared across
  separate installations.
- Configure the proxy to strip untrusted forwarding headers and set the real
  client address. Set `SERVEIT_TRUSTED_PROXY_CIDRS` only to the exact trusted
  proxy addresses visible to the application. Without it, the proxy's address
  is used, which can group multiple users under one limit.
- Validate TLS with a publicly trusted certificate, cookie settings, browser
  origin checks, WebSocket behavior, and MCP authentication on every exposed
  route. Protect or disable first-time setup until an initial account exists.

## Credentials and authorization

- Use administrator-prepared workload namespaces, scoped service accounts,
  per-instance management service accounts, and the rotating-token workflow
  in [least-privilege.md](least-privilege.md). Remove unused credential Secrets
  and revoke credentials at their issuer where possible.
- Instance MCP credentials have a user-selected lifetime of at least one day
  or no expiry, and have `read`, `benchmark`, or `operate` scope. The internal signing key remains a powerful
  Secret; rotate it if exposed. Legacy static bearer keys are rejected unless
  `SERVEIT_ALLOW_LEGACY_MCP_TOKEN=true` is explicitly enabled.
- Restrict launcher Secret and deployment access to its management namespace.
  Namespace-scoped Secret access still grants the launcher broad visibility
  into that namespace; it must not contain unrelated credentials.
- Establish namespace ResourceQuota, GPU quota, storage quota and scheduler
  controls. The launcher validates instance size inputs, but does not provide
  comprehensive per-user GPU usage quotas or distributed job admission.
- Model metadata (`/api/model-info`, `preview_test_plan`) is resolved with the
  caller's token when provided in `X-HuggingFace-Token` or the wizard payload;
  callers that omit a token fall back to the instance's `HF_TOKEN`, so any
  logged-in user can enumerate Hugging Face repos that token can read. Treat
  this as an accepted single-admin-instance trade-off, or restrict egress to
  public HF endpoints / unset `HF_TOKEN` and require per-caller tokens.

## Network, data and operations

- Restrict egress by approved CIDRs/ports or an FQDN-aware gateway. Default
  policies permit broad destinations on selected ports. Account for DNS,
  GitHub, registries, model downloads, cluster APIs, routes and MLflow.
- Centralize security audit logs, alert on login/credential failures, monitor
  token rotation, and test backup/restore. Local 90-day audit databases are
  not an independent or tamper-resistant audit system.
- Scan and pin container dependencies and images, use a production WSGI
  server, and configure resource limits and availability checks.
- Have an independent reviewer assess authentication, authorization, workload
  isolation, cluster permissions, SSRF, and the public ingress before launch.

The current browser UI uses inline scripts, so CSP still permits `unsafe-inline`.
Model workload images may execute model-provided code and the current GPU
templates remain privileged; restrict who can submit those workloads.
