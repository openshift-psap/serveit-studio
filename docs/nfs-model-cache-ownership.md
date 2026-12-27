# One-time fix: model-cache NFS export ownership (Fire Athena)

**Symptom.** Model download jobs (Step 3 → Download, or a recipe run's
model-download stage) fail in under a minute with `BackoffLimitExceeded`.
Pod logs (while they still exist) show:

```
PermissionError: [Errno 13] Permission denied: '/model-cache/huggingface/.locks/...'
```

The jobs run under OCP's random per-pod uid against AUTH_UNIX NFS exports
(`nfs-rwx`, e.g. `model-cache-66lrw` / `model-cache-k6qsd`, server
`172.30.172.16`). Root-squash is not the issue; the issue is that the
export tree is owned by root/gid `1001020000` and the job uid is
nobody-like — it cannot mkdir `.locks/<repo>`, and without that
`huggingface_hub` never gets to "files already present, skip". A
fully-staged model does not help.

**Fix (no server-side change — default since 2026-12-28).** The NFS download
job is pinned to the uid-range start (`1001230000`) **and** renders
`supplementalGroups: [1001020000]` by default — the gid that owns the export
trees, which are group-writable. That satisfies the `.locks` mkdir and every
other write in the cache tree without touching the server. Verified live on
Fire Athena: pinned uid + this gid can `touch`/`mkdir` inside
`huggingface/.locks`; the pinned uid alone cannot.

Override the gid list with `DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS` (comma-separated,
`''` disables). Disable only on clusters whose SCC rejects gids outside the
namespace uid range — pods are then rejected at admission with a clear WHY.

**Alternative fix (one-time, server-side, ~1 minute)** — chown the export
trees to the pinned uid so the group grant is unnecessary. As root on the
NFS server (`172.30.172.16`):

```bash
chown -R 1001230000:1001230000 \
  /export/pvc-c9b951e5-b744-4e65-a4e5-825d37200ade \
  /export/pvc-92407dad-5ebc-4a78-bd06-6fafa6a8b8ac
```

`1001230000` is the start of the OpenShift uid range of the workload
namespace (`oc get namespace serveit-admin-66lrw-psap-fire-athena
-o jsonpath='{.metadata.annotations.openshift\.io/sa\.scc\.uid-range}'` →
`1001230000/10000`). With the job pinned to this uid, a single chown is all
that is needed — it stays valid for every future download job. If you use
this route, set `DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS=''` on the pod (or leave
it — the group grant is harmless when the tree is uid-owned).

If only some subtrees are off-limits to chown (e.g. reserved for another
tenant), the minimum is the huggingface cache trees and their lock dirs:

```bash
chown -R 1001230000:1001230000 \
  /export/pvc-c9b951e5-b744-4e65-a4e5-825d37200ade/huggingface \
  /export/pvc-92407dad-5ebc-4a78-bd06-6fafa6a8b8ac/huggingface
```

**Verify.** From the cluster (or the ServeIt UI), start any model download
— including re-submitting a recipe run — and watch the model-download
stage reach `staging…` and then `Model <id> is staged`. Check the job pod
logs; the `.locks` mkdir must succeed.

**Rollback.** `chown -R root:root <paths>`. No other state is touched;
AUTH_UNIX semantics are unchanged.

**Scope notes.**
- The `local_disk_path` (hostPath) staging path does not use NFS at all and
  is unaffected by this fix — see `recipe-request.md` → "Model staging".
- `serveit-cache` (topolvm/LVMS, RWO, node-local) is unaffected.
