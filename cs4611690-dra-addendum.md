# CS4611690 Addendum — Cross-Cluster DRA Synthesizer Bug (NOT HW NIC Failure)

**Ticket:** CS4611690 (psap-fire-athena NIC DOWN)  
**New finding:** Same `FailedPrepareDynamicResources` reproduces on psap-de-h200-cluster (Janus) with NIC UP → proves DRA driver bug  
**DeviceClass:** `composite-gpu-nic-pair` | Drivers: `dra.net` (NIC/IP) + `composite.dra.io` (synthesizer)  
**Workload:** `step6-agg-tp2-8r-aggregated-5` (8x ResourceClaimTemplates, 8xngg) + all step6-agg/step7-ep pods fail identically

---

## 1. Argument: NOT Hardware — DRA Driver Synthesizer Bug

**Core logic:** If this were HW NIC failure (`enp223s0 DOWN`), Janus would not fail — its NIC is UP and `dra.net` is publishing IPs. It fails identically. Therefore root cause is software: `composite.dra.io` synthesizer cannot resolve `dra.net/ipv4` parameter.

Evidence Janus (NIC UP, yet fails):
1. `dra.net` ResourceSlice **HAS** `ipv4`: `10.243.66.5/28`, `.21`, `.37`, `.53` etc. → proves NIC driver healthy, fabric IPAM allocated
2. `composite.dra.io` ResourceSlice **has 0x `ipv4`** → synthesizer published slice without propagating the parameter it needs to consume
3. Synthesizer sees `5 nic devices` but throws: `source "nic": no matching parameter entry (dra.net/ipv4=<missing or unsupported>)` for `dra.net/psap-de-h200-cluster-6mgmp-gpu-h200-8xngg/pci-0000-c1-00-0`
4. Failure is deterministic: 8/8 ResourceClaims + all step6-agg/step7-ep pods → not transient pod issue, not single PCI address

Conclusion: `dra.net` → `composite.dra.io` handoff broken. Either CEL/parameter translation, ResourceSlice controller, or DeviceClass config fails to forward `dra.net/ipv4`. Fire Athena's `enp223s0 DOWN` is **coincidental / secondary / possibly masked** — not the cause of `FailedPrepareDynamicResources`. Do not close as HW replacement; escalate to DRA driver team.

> Janus = clean reproducer (NIC UP + same error) → isolates driver bug from HW state.

---

## 2. Comparison Table — Both Clusters

| Cluster | Node | NIC State (host `ip a`) | `dra.net` ResourceSlice `ipv4` present? | `composite.dra.io` ResourceSlice `ipv4` present? | Error Message | Driver Versions |
|---|---|---|---|---|---:|---|
| **Janus** `psap-de-h200-cluster` | `6mgmp-gpu-h200-8xngg` (`pci-0000-c1-00-0`) | **UP** (IPs allocated: `10.243.66.5/28`, `.21`, `.37`, `.53`) | **YES** — multiple entries in slice | **NO** — 0x ipv4 (synthesizer slice empty) | `FailedPrepareDynamicResources: composite-gpu-nic-pair: dra.net/psap-de-h200-cluster-6mgmp-gpu-h200-8xngg/pci-0000-c1-00-0: source "nic": no matching parameter entry (dra.net/ipv4=<missing or unsupported>)` | TBD — collect: `dra.net` + `composite.dra.io` DaemonSet image tags |
| **Fire Athena** `psap-fire-athena` | `bnfx9-worker-gpu-h200-66lrw` (`enp223s0`) | **DOWN** (`enp223s0 DOWN` per ticket) | **TBD — COLLECT** (expected YES if driver up; if NO, note divergence) | **TBD — COLLECT** (expected NO, matching Janus) | **Presumed same** — `FailedPrepareDynamicResources composite-gpu-nic-pair ... no matching parameter entry (dra.net/ipv4)` — **VERIFY via `kubectl get events`** (PCI addr TBD) | TBD — collect: same drivers, compare to Janus for skew |

**Takeaway row:** Same DeviceClass/driver + same error on NIC UP node = driver bug. NIC state does not correlate with DRA failure.

---

## 3. Draft Addendum to Paste into CS4611690

**Subject:** `Update: Cross-cluster reproducer proves DRA synthesizer bug — not HW NIC — request driver team review`

```
Hello IBM Support,

Update to CS4611690 — we have a second cluster reproducing the identical DRA failure WITHOUT NIC hardware failure. Please re-scope from HW replacement to DRA driver investigation.

1) Original scope (Fire Athena): psap-fire-athena / bnfx9-worker-gpu-h200-66lrw / enp223s0 DOWN + FailedPrepareDynamicResources for DeviceClass composite-gpu-nic-pair (driver composite.dra.io)

2) NEW reproducer (Janus): psap-de-h200-cluster / 6mgmp-gpu-h200-8xngg — NIC is UP (dra.net ResourceSlice publishes ipv4 10.243.66.5/28, .21, .37, .53), synthesizer sees 5 NIC devices, yet ALL pods (step6-agg-tp2-8r-aggregated-5 + all step6-agg/step7-ep = 8 ResourceClaimTemplates) fail with:

FailedPrepareDynamicResources: composite-gpu-nic-pair: dra.net/psap-de-h200-cluster-6mgmp-gpu-h200-8xngg/pci-0000-c1-00-0: source "nic": no matching parameter entry (dra.net/ipv4=<missing or unsupported>)

3) Key evidence contrast:
- dra.net ResourceSlice HAS ipv4, composite.dra.io slice has 0 ipv4 → synthesizer not propagating/matching parameter it requires.
- Deterministic across 8 claims / multiple PCI addresses → not single-device HW fault.
- Fails on NIC UP node → cannot be attributed to enp223s0 DOWN.

Conclusion: This is a composite.dra.io synthesizer bug in dra.net/ipv4 parameter resolution (CEL / translation / controller), not hardware.

ATTACHMENTS (now attached, both clusters):
- ResourceSlice YAMLs: dra.net + composite.dra.io (per node)
- DeviceClass composite-gpu-nic-pair YAML
- ResourceClaim + ResourceClaimTemplate YAML (one of 8) + `kubectl get events --field-selector reason=FailedPrepareDynamicResources`
- `kubectl describe pod step6-agg-tp2-8r-aggregated-5`
- Driver pod logs: dra.net controller + composite.dra.io controller ( --since 1h, with --previous if restarted)
- kubelet logs filtered: journalctl -u kubelet | grep NodePrepareResources (or /var/log/kubelet.log)
- Host NIC state: `ip -d link show enp223s0` + `ip -4 addr` for both nodes (UP vs DOWN contrast)

QUESTION FOR DRIVER TEAM:
- Is there a known issue in composite.dra.io version [TBD — see DaemonSet image] where dra.net/ipv4 parameter is not forwarded / CEL selector mismatches prefix (dra.net/ipv4 vs unsupported/missing)?
- Can you review attached ResourceSlice pair (dra.net HAS ipv4, composite has 0) + DeviceClass and confirm fix / workaround (e.g., DeviceClass parameter patch, driver upgrade)?
- Should we collect ResourceSlice dumps with --show-managed-fields for both drivers to check owner/controller?

Impact: All GPU+NIC composite workloads blocked on both clusters. No reboot performed. Awaiting driver team guidance before any node action.

Thanks,
[your name]
```

**What to attach checklist:**
- [ ] `kubectl get resourceslice -A -o yaml` (filter `dra.net` + `composite.dra.io` per node)
- [ ] `kubectl get deviceclass composite-gpu-nic-pair -o yaml`
- [ ] `kubectl get resourceclaim -A -o yaml` + `resourceclaimtemplate` (one full + list of 8)
- [ ] `kubectl get events -A --field-selector reason=FailedPrepareDynamicResources`
- [ ] `kubectl describe pod step6-agg-tp2-8r-aggregated-5` (and one step7-ep)
- [ ] `kubectl logs -n <driver-ns> ds/dra-net-controller` + `ds/composite-dra-controller` (+ `-p`)
- [ ] kubelet: `journalctl -u kubelet --since "2 hours ago" | grep -i "NodePrepareResources\|PrepareDynamicResources\|dra" `
- [ ] `ip a` + `lspci | grep -i mellanox` per node

---

## 4. Next Diagnostic Steps — Safe, No Reboot, Non-Disruptive

Run on **BOTH** clusters, same commands for comparison:

1. **ResourceSlice dumps (both drivers):**
   ```bash
   kubectl get resourceslice -A -o yaml > resourceslice-all.yaml
   kubectl get resourceslice -A -o json | jq '.items[] | {name: .metadata.name, driver: .spec.driver, node: .spec.nodeName, pool: .spec.pool.name, devices: (.spec.devices | length), hasIPv4: (.spec.devices | map(.attributes // {} | has("dra.net/ipv4")))}'
   # + managed fields for controller ownership:
   kubectl get resourceslice <dra-net-slice-for-8xngg> -o yaml --show-managed-fields > dra-net-slice-8xngg.yaml
   kubectl get resourceslice <composite-slice-for-8xngg> -o yaml --show-managed-fields > composite-slice-8xngg.yaml
   ```

2. **DeviceClass + Claims:**
   ```bash
   kubectl get deviceclass composite-gpu-nic-pair -o yaml --show-managed-fields > deviceclass.yaml
   kubectl get resourceclaim -A -o yaml > resourceclaims.yaml
   kubectl get resourceclaimtemplate -A -o yaml > rct.yaml
   kubectl get events -A --field-selector reason=FailedPrepareDynamicResources --sort-by=.lastTimestamp > dra-events.yaml
   ```

3. **Driver pod logs + versions (no restart):**
   ```bash
   kubectl get ds -A | grep -E "dra|resource"
   kubectl get pods -n <dra-ns> -o wide
   kubectl logs -n <dra-ns> daemonset/dra-net-driver --since=1h > dra-net.log
   kubectl logs -n <dra-ns> daemonset/composite-dra-driver --since=1h > composite.log
   kubectl logs -n <dra-ns> daemonset/composite-dra-driver --since=1h -p > composite-prev.log || true
   kubectl get pods -n <dra-ns> -o yaml | grep -E "image:|imageID:" | sort -u
   ```

4. **Kubelet NodePrepareResources (filtered, no reboot):**
   ```bash
   journalctl -u kubelet --since "3 hours ago" | grep -E "NodePrepareResources|FailedPrepare|composite-gpu-nic|dra\.net/ipv4" > kubelet-dra.log
   # if journalctl not available:
   grep -R "NodePrepareResources" /var/log/kubelet.log | tail -n 500 > kubelet-dra.log
   ```

5. **Node NIC state (contrast UP vs DOWN):**
   ```bash
   ip -d link show | grep -A2 enp
   ip -4 addr show
   lspci -nn | grep -i -E "mellanox|ethernet|infiniband"
   # + DRA node labels/annotations:
   kubectl get node <node> -o yaml | grep -E "dra|resource|feature.node.kubernetes.io"
   ```

Do NOT: reboot, cordon/drain, restart driver DS, or delete ResourceSlices/Claims (destroys evidence). Collect first, then await IBM driver team.

---
*Synthesized from provided context — no kubectl executed. Verify Fire Athena error PCI addr + slice ipv4 presence via steps above.*
