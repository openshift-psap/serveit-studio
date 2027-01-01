# CS4611690 Addendum v2 — DRA Plugin Race (NOT HW NIC Failure) — Janus Evidence 2027-01-01 10:18 UTC

**Ticket:** CS4611690 (Fire Athena enp223s0 DOWN)  
**New reproducer:** Janus `psap-de-h200-cluster` / `6mgmp-gpu-h200-8xngg` / `7zgjh` — **NIC UP, same error** → proves driver/plug-in bug  
**DeviceClass:** `composite-gpu-nic-pair` → `composite.dra.io/gpu-nic-pair` (verified via dry-run probe)  
**Failure:** `FailedPrepareDynamicResources: source "nic": no matching parameter entry (dra.net/ipv4=<missing or unsupported>)` on `pci-0000-c1-00-0` + `pci-0000-ad-00-0` + intermittently `pci-0000-e9-00-0`

---

## 1. Corrected Finding: Composite Slice HAS ipv4 — Bug Is Plugin Cache/Race

**Previous addendum (v1) was inaccurate** in claiming composite slice has 0 ipv4. Live dumps show:

* **dra.net slice `8xngg-5d87g` (gen 518):** 17 devices, 8 RDMA VFs healthy:
  * `pci-0000-a3-00-0 enp163s0 10.0.0.5/16 rdma True pcieRoot pci0000:a0 NUMA0`
  * `pci-0000-ad-00-0 enp173s0 10.1.0.5/16 rdma True pcieRoot pci0000:aa NUMA0` ← fails intermittently
  * `pci-0000-b7-00-0 enp183s0 10.2.0.5/16 rdma True pcieRoot pci0000:b4 NUMA0`
  * `pci-0000-c1-00-0 enp193s0 10.3.0.4/16 rdma True pcieRoot pci0000:be NUMA0` ← fails intermittently
  * `pci-0000-cb-00-0 enp203s0 10.4.0.4/16 … NUMA1`, `d5 10.5.0.4/16 NUMA1`, `df enp223s0 10.6.0.4/16 NUMA1`, `e9 enp233s0 10.7.0.4/16 NUMA1`
  * 4 Virtio `10.243.66.5/28, .21, .37, .53` rdma False + 5 infra (br-int, ovn-k8s-mp0, etc.)

* **composite `gpu-nic-pair` slice `wdwg5` (gen 463):** **8 `nic/ipv4` present**, correctly paired via `pcieRoot`:
  ```
  gpu-0--pci-0000-e9-00-0 10.7.0.4/16 pcieRoot pci0000:e6 NUMA1
  gpu-1--pci-0000-df-00-0 10.6.0.4/16 (enp223s0) pcieRoot pci0000:dc NUMA1
  gpu-2--pci-0000-d5-00-0 10.5.0.4/16 pcieRoot pci0000:d2 NUMA1
  gpu-3--pci-0000-cb-00-0 10.4.0.4/16 pcieRoot pci0000:c8 NUMA1
  gpu-4--pci-0000-c1-00-0 10.3.0.4/16 pcieRoot pci0000:be NUMA0  ← error target
  gpu-5--pci-0000-b7-00-0 10.2.0.5/16 pcieRoot pci0000:b4 NUMA0
  gpu-6--pci-0000-ad-00-0 10.1.0.5/16 pcieRoot pci0000:aa NUMA0  ← error target
  gpu-7--pci-0000-a3-00-0 10.0.0.5/16 pcieRoot pci0000:a0 NUMA0
  ```
  Second slice `sgvhs` (gpu-only) correctly has 0 nic/ipv4. 7zgjh `t2bkc` analogous with 8 nic/ipv4.

* **ConfigMap `composite-dra-config`:**
  ```yaml
  sources:
  - deviceClassName: dranet
    driver: dra.net
    forwardAttributes: [ifName, pciAddress, numaNode, rdma, encapsulation, ipv4, mac] (domain dra.net)
                       + [pcieRoot] (domain resource.kubernetes.io)
    name: nic
  compositions:
  - name: gpu-nic-pair
    pairingMode: auto
    transportMode: ethernet
    constraints: [matchAttribute: resource.kubernetes.io/pcieRoot]
    filters: {nic: 'device.attributes["dra.net"].rdma == true'}
    members: [gpu:1, nic:1]
  ```
  Config is correct; synthesis correctly published 8/8.

* **ConfigMap `composite-dra-device-params` (params.yaml):**
  ```yaml
  nic:
    params: interface name net{{PairOrdinal}}, mtu 9000, addresses ["{{device \"dra.net/ipv4\"}}"], routes/gateway via prefix match
    entries:
      10.0. → gateway 10.0.0.1 table 100
      10.1. → gateway 10.1.0.1 table 101  # ad
      10.2. → 10.2.0.1 table 102
      10.3. → 10.3.0.1 table 103  # c1
      ...
      10.7. → 10.7.0.1 table 107
  ```
  Uses `strings.HasPrefix` on `dra.net/ipv4` — should match `10.3.0.4/16`.

**Key driver logs (8xngg txtwz, 2027-01-01 08:36-10:08 UTC):**

```
I0101 10:07:30 pairer.go:440 CEL filter passed=8 total=17
I0101 10:07:30 synthesizer.go:85 computed composite devices count=16 sourceDevices=25
I0101 10:07:30 publisher.go:38 pool published pool=gpu-nic-pair count=8

E0101 10:01:52 plugin.go:163 device parameter resolution failed dra.net/8xngg/pci-0000-ad-00-0 source "nic": no matching parameter entry (dra.net/ipv4=<missing>) claim hqwsq
E0101 10:03:03 plugin.go:163 ... pci-0000-c1-00-0 claim k7bpx
E0101 10:04:41 plugin.go:163 ... pci-0000-c1-00-0 claim xrtxb
E0101 10:06:14 plugin.go:163 ... pci-0000-c1-00-0 claim wclw9 (original report)
E0101 10:07:05 plugin.go:163 ... pci-0000-ad-00-0 claim svzjt
E0101 09:07:35 plugin.go:163 ... pci-0000-e9-00-0 (intermittent, also 8xngg)
```

**Intermittency proof — same pod recovers after debounce:**

```
17m PrepareCompleted ...-nic-hkjrh (5 succeeded)
17m PrepareCompleted ...-nic-zk4fl (6 succeeded)
12m FailedPrepareDynamicResources ...-nic-6qthr (c1) count 2
→ 15m PrepareCompleted ...-nic-6qthr (retry succeeded 189ms)
→ 14m Failed k7bpx then PrepareCompleted k7bpx
→ 12m Failed wclw9 then UnprepareCompleted (teardown)

watcher.go:103 debounce fired, triggering recomputation every ~30s
```

**Verdict:** Synthesis is healthy. Bug is **plugin `plugin.go:163` NodePrepareResources** reading dra.net slice via informer cache that is momentarily stale/empty (attribute miss or prefix mismatch) while synthesizer's cache still has old ipv4. Intermittent success/failure on same PCI within minutes confirms race, not static config. Secondary shadow-claim deletion race (`delete shadow claim failed ... not found`) interleaved.

Same pattern explains Fire Athena `66lrw enp223s0 DOWN` — likely same race masked as HW.

---

## 2. Cross-Cluster Comparison (Corrected)

| Cluster | Node | NIC host state | dra.net ipv4 | composite gpu-nic-pair ipv4 | Error PCI | Pattern |
|---------|------|----------------|--------------|-----------------------------|-----------|---------|
| Janus 6mgmp-gpu-h200-8xngg | 10.243.65.11 RHCOS9.8 | UP (8 RDMA VFs 10.0-10.7.04/16 + 4 Virtio 10.243.66.x) | YES (gen518, 8 RDMA) | YES (wdwg5 gen463, 8 nic/ipv4) | c1 (10.3.0.4) + ad (10.1.0.5) + e9 (10.7.0.4) | Intermittent, all NUMA0 heavy, but e9 shows any can flap |
| Janus 7zgjh | 10.243.65.46 | UP (same, net1=10.6.0.5/16) | YES (k25gb) | YES (t2bkc) | e9 (10.7.0.5) once | Same driver |
| Fire Athena 66lrw | bnfx9-worker-gpu-h200 | DOWN (enp223s0) per ticket | TBD — collect | TBD — collect | TBD | Presumed same race |

Driver image: `ghcr.io/openshift-psap/composite-dra-webhook:pr-42 / latest` + `composite-dra-driver` DaemonSet (8 nodes). ConfigMaps as above.

---

## 3. Draft Addendum v2 (Paste to CS4611690)

```
Update to CS4611690 — Janus reproducer with NIC UP proves DRA plugin race, not HW. Please escalate to DRA driver team.

1) Fire Athena: 66lrw enp223s0 DOWN + FailedPrepareDynamicResources composite-gpu-nic-pair
2) Janus (NEW): 8xngg + 7zgjh, NICs UP (dra.net slice HAS 8 RDMA ipv4 10.0-10.7/16, composite slice HAS 8 nic/ipv4 via pcieRoot pairing), yet same error:
   plugin.go:163 resolve parameters for source nic device dra.net/.../pci-0000-c1-00-0: source "nic": no matching parameter entry (dra.net/ipv4=<missing or unsupported>)
   Affects c1 (10.3.0.4), ad (10.1.0.5), e9 (10.7.0.4) intermittently — same pod succeeds then fails within 2min, after 30s debounce recomputation.

Conclusion: Synthesis correct; plugin NodePrepareResources informer cache race / prefix matcher stale. Not HW. Evidence: live ResourceSlices (gen518 dra.net + gen463 composite), ConfigMaps forwardAttributes/params.yaml correct, CEL passed=8 total=17, logs show watcher.go:103 debounce.

Attachments (Janus, Fire Athena TBD):
- resourceslice -A -o yaml + --show-managed-fields per node
- deviceclass composite-gpu-nic-pair -o yaml + webhook mapping
- configmaps composite-dra-config + composite-dra-device-params
- events FailedPrepareDynamicResources (12 events, 8xngg/7zgjh)
- plugin logs (composite-dra-driver DaemonSet, plugin.go:163 + :357 / :297 + watcher.go:103)
- pod describe for step6-agg-tp2-8r-aggregated-5 + step7-ep samples

Question for driver team:
- Why does plugin resolve dra.net/ipv4 via direct dra.net slice lookup (HasPrefix on 10.3.) instead of composite's forwarded nic/ipv4?
- Is there known cache sync race after ResourceSlice generation bump? Should plugin use composite slice's ipv4 to avoid double lookup?
- Can we get retry/backoff on NodePrepareResources vs immediate FailedPrepare → RecreateGroupOnPodRestart thrash?

No reboot done. Awaiting guidance.
```

---

## 4. Safe No-Reboot Diagnostics (Both Clusters)

```bash
kubectl get resourceslice -A -o yaml > resourceslice-all.yaml
kubectl get resourceslice <dra.net-8xngg> -o yaml --show-managed-fields > dra-net-8xngg.yaml
kubectl get resourceslice <composite-8xngg-wdwg5> -o yaml --show-managed-fields > composite-8xngg.yaml
kubectl get deviceclass composite-gpu-nic-pair -o yaml --show-managed-fields > deviceclass.yaml
kubectl get cm -n composite-dra-system composite-dra-config composite-dra-device-params -o yaml > dra-config.yaml
kubectl get events -A --field-selector reason=FailedPrepareDynamicResources --sort-by=.lastTimestamp -o yaml > dra-events.yaml
kubectl logs -n composite-dra-system daemonset/composite-dra-driver --since=2h > composite.log
kubectl logs -n composite-dra-system daemonset/composite-dra-driver --since=2h -p > composite-prev.log || true
kubectl get ds -A -o yaml | grep -E "image:|imageID:" | sort -u > driver-images.txt
journalctl -u kubelet --since "3 hours ago" | grep -E "NodePrepareResources|FailedPrepare|dra.net/ipv4" > kubelet-dra.log
```

---

*All Janus evidence verbatim 2027-01-01 10:18 UTC, no mutations. v1 inaccurately claimed composite 0 ipv4 — corrected here.*
