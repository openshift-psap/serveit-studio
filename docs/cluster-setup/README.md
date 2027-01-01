# Cluster setup — running ServeIt on your OpenShift cluster

This guide covers how an administrator prepares a cluster for ServeIt Studio, whether for a standalone instance route or for a launcher-managed deployment. Each organization runs its own ServeIt installation, manages its own users, and connects its own clusters — a customer's deployment does not depend on the project author's identity provider.

> **Deployment model:** Put the launcher and every instance route behind the same authenticated ingress or identity-aware proxy, including `/mcp` and direct instance routes. Configure SSO and MFA at that gateway. The application still requires its own login/session or API key — it does not implement SSO or MFA itself. The deployment owner supplies the public DNS name, TLS certificate, and ingress settings.

ServeIt workload users can create privileged GPU pods. Use dedicated worker nodes or clusters for trusted users; an OpenShift namespace is not a host-security boundary for these workloads.

---

## 1. Public deployment security

- Gateway-level request rate limits, concurrent connection limits, body-size limits and abuse alerting. The application applies SQLite-backed client/account limits, but local limits are not shared across installations.
- Configure the proxy to strip untrusted forwarding headers and set the real client address. Set `SERVEIT_TRUSTED_PROXY_CIDRS` only to the exact trusted proxy addresses visible to the app.
- Validate TLS with a publicly trusted certificate; review cookie settings, browser origin checks, WebSocket behavior, and MCP authentication on every exposed route. Protect or disable first-time setup until an initial account exists.

**Credentials and authorization**

- Use administrator-prepared workload namespaces, scoped service accounts, per-instance management service accounts, and the rotating-token workflow (see §2). Remove unused credential Secrets and revoke credentials at their issuer where possible.
- Instance MCP credentials have a user-selected lifetime of at least one day or no expiry, with `read`, `benchmark`, or `operate` scope. The internal signing key remains a powerful Secret; rotate it if exposed. Legacy static bearer keys are rejected unless `SERVEIT_ALLOW_LEGACY_MCP_TOKEN=true` is explicitly enabled.
- Restrict launcher Secret and deployment access to its management namespace.
- Establish namespace ResourceQuota, GPU/storage quotas and scheduler controls. The launcher validates instance size inputs but does not provide comprehensive per-user GPU quotas or distributed job admission.
- Model metadata (`/api/model-info`, `preview_test_plan`) is resolved with the caller's token when provided in `X-HuggingFace-Token` or the wizard payload; callers that omit a token fall back to the instance's `HF_TOKEN`. Treat this as a single-admin-instance trade-off or restrict egress / require per-caller tokens.

**Network, data and operations**

- Restrict egress by approved CIDRs/ports or an FQDN-aware gateway. Account for DNS, GitHub, registries, model downloads, cluster APIs, routes and MLflow.
- Centralize security audit logs, alert on login/credential failures, monitor token rotation, and test backup/restore. Local 90-day audit databases are not tamper-resistant.
- Scan and pin container dependencies and images, use a production WSGI server, and configure resource limits and availability checks.
- Have an independent reviewer assess auth, cluster permissions, SSRF, and the public ingress before launch.

The current browser UI uses inline scripts, so CSP still permits `unsafe-inline`. Model workload images may execute model-provided code and the current GPU templates remain privileged — restrict who can submit those workloads.

---

## 2. Scoped OpenShift permissions

This example uses OpenShift user `alice` and a **dedicated**, pre-created namespace `serveit-alice`. Replace both values consistently for your cluster. The namespace must not contain unrelated workloads or secrets: pod creation, exec, Secret reads and service-account token creation give the user substantial control over everything in that namespace.

### Administrator setup

Create the namespace and apply the generated RBAC:

```bash
oc create namespace serveit-alice
python3 deployment/scoped-rbac.py --user alice --namespace serveit-alice | oc apply -f -
```

For the current GPU inference templates, an administrator may instead add `--enable-inference-prereqs`. The generated SCC and EPP binding are optional cluster-admin-managed resources, separate from the user's RBAC:

```bash
python3 deployment/scoped-rbac.py --user alice --namespace serveit-alice --enable-inference-prereqs | oc apply -f -
```

The equivalent static examples are [RBAC](serveit-scoped-rbac-example.yaml) and [OpenShift SCC/EPP binding](serveit-scoped-scc-example.yaml). The generated RBAC is authoritative; a regression test checks the static RBAC matches it.

### Exact user access

The cluster-scoped inventory role grants only `get` and `list`:

| API group | Resources | Why |
|---|---|---|
| core | nodes, pods, persistentvolumes, persistentvolumeclaims, configmaps | GPU/node inventory, cluster GPU use, storage coverage, RDMA plugin configuration |
| apps | daemonsets, deployments | network/plugin and infrastructure discovery |
| storage.k8s.io | storageclasses | storage selection |
| resource.k8s.io | resourceclaims, resourceclaimtemplates, deviceclasses, resourceslices | DRA inventory and allocation |
| apiextensions.k8s.io | customresourcedefinitions | infrastructure capability checks |
| operators.coreos.com | clusterserviceversions | operator version inventory |
| mellanox.com | nicclusterpolicies | network version inventory |
| operator.istio.io | istios | service mesh version inventory |
| config.openshift.io | infrastructures, clusterversions | cluster type and version |
| sriov.openshift.io | sriovnetworknodepolicies | read-only SR-IOV discovery |

Cluster-wide pod, PVC, ConfigMap and deployment reads expose metadata/specs from other namespaces. They do not grant access to Secret objects. A cluster that cannot allow those inventory reads needs a separately trusted inventory service; removing them can make cluster-wide GPU availability unknown.

Inside `serveit-alice`, the Role grants:

| API group | Resources | Verbs |
|---|---|---|
| core | pods | get, list, create, delete, patch, watch |
| core | pods/log | get |
| core | pods/exec | create |
| core | serviceaccounts/token | create for `default` and the three EPP service accounts; managed workload identities may also renew their own token |
| core | services, persistentvolumeclaims, serviceaccounts, configmaps, secrets | get, list, create, delete, patch |
| core | endpoints | get, list |
| apps | deployments, daemonsets, statefulsets | get, list, create, delete, patch, update |
| batch | jobs | get, list, create, delete, patch, watch |
| rbac.authorization.k8s.io | roles, rolebindings | get, list, create, delete, patch |
| leaderworkerset.x-k8s.io | leaderworkersets | get, list, create, delete, patch, update |
| inference.networking.k8s.io | inferencepools | get, list, create, delete, patch, watch |
| gateway.networking.k8s.io | gateways, httproutes | get, list, create, delete, patch |
| route.openshift.io | routes | get, list, create, delete, patch |
| networking.istio.io | destinationrules | get, list, create, delete, patch |
| resource.k8s.io | resourceclaims, resourceclaimtemplates | get, list, create, delete, patch, update |
| monitoring.coreos.com | podmonitors | get, list, create, delete, patch |
| k8s.cni.cncf.io | network-attachment-definitions | get, list |
| project.openshift.io | projects | get (only the dedicated project; enables filtered project discovery) |
| core | namespaces | get in the dedicated namespace (enables OpenShift's filtered project listing) |
| inference.networking.x-k8s.io, llm-d.ai | inferenceobjectives, inferencemodelrewrites | get, list, watch |

The last row lets Kubernetes admit the EPP Role that ServeIt creates; Kubernetes still enforces its RBAC escalation rules. No cluster-scoped Secret access, cluster role/binding writes, SCC writes, `bind`, or `escalate` are granted.

### SCC and workload caveats

The current aggregated, PD and EP templates request `privileged: true`, root, `hostPID: true`, and a `/dev/infiniband` hostPath; some configurations also use hostPath model or KV storage. Therefore the optional example SCC permits these for **only** `system:serviceaccount:serveit-alice:llm-d-modelserver`. A user able to create pods as that service account can exercise those host-level privileges. Namespace scoping is not a host-security boundary in that case. Grant it only to trusted users on appropriately isolated worker nodes. The separate EPP binding grants TokenReview and SubjectAccessReview creation to the three named EPP service accounts.

The optional `ib-hca-discovery` DaemonSet is created only in the dedicated workload namespace, uses that namespace's `llm-d-modelserver` service account, and does not mount a service-account token or use host networking. Its privileged host device mounts still require dedicated trusted workers. The scanner credential only reads DaemonSets cluster-wide; DaemonSet writes are granted by the namespace Role, never the cluster inventory role.

Standalone CUDA and vLLM were validated on H200 using OpenShift `restricted-v2` without privileged/hostPID access, but the equivalent ServeIt LWS did not yet serve reliably. The existing ServeIt templates retain their required privileges until that full deployment path is validated. DRA namespace labels, SR-IOV operator resources, registry pull secrets and monitoring access may need separate administrator setup; the scoped user cannot modify cluster storage classes or install cluster operators.

### Namespace discovery and registration

In **New Cluster**, provide OpenShift credentials and choose **Find eligible namespaces**. The launcher lists visible OpenShift projects (or Kubernetes namespaces / the current kubeconfig namespace when available) and performs SelfSubjectAccessReviews for each candidate. Only namespaces passing every required review are returned. A single eligible namespace is selected automatically at registration; with multiple, choose one explicitly. Discovery does not reserve the namespace or prove SCC, controller or scheduling readiness. Only one ServeIt instance may use a dedicated namespace per registered API endpoint; deleting the instance does not delete the administrator-owned namespace.

For existing registrations without a configured namespace, select an administrator-prepared namespace when creating an instance. The launcher rechecks permissions before provisioning and rejects a namespace already used by another instance on the same registered API endpoint. New instance creation requires remote credentials; a local registration without credentials cannot provision an instance. Existing legacy instances continue to run.

`deployment/deploy.py --namespace` selects where ServeIt itself runs; it does not select the remote workload namespace. Cluster credentials and Kubernetes RBAC are the security boundary: a credential with broader permissions retains them even when ServeIt is configured to use a dedicated namespace.

MCP clients can call `discover_workload_namespaces`, then pass `workload_namespace` to `create_cluster`; omitting it triggers discovery. For large clusters (over 200 visible candidates), specify the namespace explicitly. See [Reference — Launcher REST](../reference.md#launcher-rest).

### Managed workload-token rotation

An administrator can opt a service-account kubeconfig Secret into automatic rotation by labeling it `serveit.io/rotating-kubeconfig=true`. Its selected context must use the service account's namespace and verified TLS; the account must be allowed to create its own `serviceaccounts/token` resource. The launcher requests a 24-hour token and renews it when 12 hours remain, verifies the new identity, and updates the existing management Secret in place. An optional `serveit.io/credential-proxy` annotation supplies the cluster proxy URL. Rotation failures retain the current credential and are written to the security audit log. The Secret must be mounted as a directory, not `subPath`, for Kubernetes to propagate updates. The launcher must remain running and able to reach the remote API before the current token expires; expired tokens require an administrator-issued replacement. Token renewal does not restart instance pods or interrupt active benchmarks.

The remote Role and RoleBinding granting scanner self-renewal are administrator-managed. Workload TokenRequest permissions are limited to the named EPP accounts, `default` for monitoring, and the workload identity itself.

Scoped (dedicated-namespace) instances additionally receive a namespace-scoped Role in `openshift-monitoring` — `services`, `endpoints`, `pods` get/list and `pods/portforward` create — bound to the workload identity by the same administrator-applied manifest (`deployment/scoped-rbac.py`). It grants read-only access to the platform monitoring stack and exists so the benchmark can discover and port-forward to thanos-querier / prometheus-k8s for the vLLM Metrics tab and EPP tuning; without it metrics collection is disabled and only guidellm-derived results are available. Secrets in `openshift-monitoring` are not touched.

Thanos reachability is verified automatically — no URL is ever configured. At cluster registration the launcher probes the target cluster through the workload kubeconfig (discover thanos-querier / prometheus services, port-forward to the best candidate, query `/api/v1/query?query=up`) and refuses to register the cluster until the probe succeeds — the same discovery the optimizer performs at benchmark time. Instance creation re-probes the cluster and the result is persisted on the cluster record (`thanos_status` / `thanos_detail` / `thanos_checked_at`) and shown as a ✓/✗ badge next to the cluster in the dashboard. There is no user-facing Thanos URL field; if a cluster's monitoring grant is revoked after registration, the probe fails at instance creation with the exact permissions to restore (re-applying the manifest above), not at the first benchmark.

Security audit events are stored separately from the user-clearable console log in `launcher-security-audit.db` or `instance-security-audit.db` beside the application database, with mode `0600`. Events older than 90 days are pruned by default; `SERVEIT_AUDIT_RETENTION_DAYS` accepts 1–3650 days. Export these files to your centralized logging system if they must survive PVC loss.

Login attempts are counted atomically in SQLite by a keyed hash of client and account, plus a client-wide limit. Limits survive process restarts and the service returns HTTP 429 with `Retry-After`. The peer address is used by default; after configuring the ingress to sanitize forwarded headers, set `SERVEIT_TRUSTED_PROXY_CIDRS` to the exact ingress-proxy networks so the server can identify the original client. Do not trust an entire pod network. Rate limits are per installation and are not a substitute for ingress abuse controls.

`--egress-tcp-cidrs` together with `--egress-tcp-ports` allows administrators to restrict management-pod TCP destinations to explicit IPv4 networks; the launcher applies the same CIDRs when creating instance egress policies. DNS policy and existing connections must be validated for the cluster before enforcing a narrower destination list.

---

### GPU + RDMA NIC pairing (DRA)

ServeIt runs P/D and EP exclusively over **DRA with PCIe affinity** (`composite.dra.io/gpu-nic-pair`). The Composite DRA driver pairs each GPU with its closest RDMA NIC via `pcieRoot` and publishes `8` composite devices per H200 node. The pod discovery script `discover_ib_hca.sh` selects verbs devices (`mlx5_*` vs `ibp*`), sets `NCCL_IB_HCA`, `UCX_NET_DEVICES`, `NCCL_SOCKET_IFNAME`, and fails closed if RDMA is unavailable. See the dedicated guide:

- [GPU + RDMA NIC Pairing with PCIe Affinity (DRA) — Composite-driver-only](gpu-rdma-pairing.md)

### Example manifests

- [RBAC — scoped user + inventory](serveit-scoped-rbac-example.yaml) — authoritative output of `deployment/scoped-rbac.py --user alice --namespace serveit-alice` (static snapshot, regression-tested).
- [SCC/EPP — privileged inference prerequisites](serveit-scoped-scc-example.yaml) — optional, cluster-admin-only (`--enable-inference-prereqs`).

```
# Regenerate authoritatively:
python3 deployment/scoped-rbac.py --user alice --namespace serveit-alice | oc apply -f -
python3 deployment/scoped-rbac.py --user alice --namespace serveit-alice --enable-inference-prereqs | oc apply -f -
```
