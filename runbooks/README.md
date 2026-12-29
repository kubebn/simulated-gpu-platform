# Runbooks

Select the right Kubernetes context first (`kubectl config current-context`, then `kubectl config use-context <context>`). The commands in these runbooks name no context and act on whatever is selected.

| Alert | Severity | Meaning | Runbook |
|---|---|---|---|
| GpuMissing | critical | A node reports fewer GPUs than before | [GpuMissing](GpuMissing.md) |
| GpuMetricsLost | critical | A node that reported GPUs reports none | [GpuMetricsLost](GpuMetricsLost.md) |
| GpuEccErrors | critical | A GPU has uncorrectable memory errors | [GpuEccErrors](GpuEccErrors.md) |
| GpuNvlinkErrors | warning | A GPU has many NVLink errors per second | [GpuNvlinkErrors](GpuNvlinkErrors.md) |
| GpuNodeQuarantined | warning | NVSentinel cordoned a node for a GPU fault | [GpuNodeQuarantined](GpuNodeQuarantined.md) |
| GpuBreakerTripped | critical | NVSentinel stopped cordoning and uncordoning | [GpuBreakerTripped](GpuBreakerTripped.md) |
| NvsentinelDown | critical | An NVSentinel component is not running | [NvsentinelDown](NvsentinelDown.md) |
| GpuXidError | critical | The driver reported a GPU error number | [GpuXidError](GpuXidError.md) |
| GpuRowRemapFailed | critical | GPU memory cannot be repaired any more | [GpuRowRemapFailed](GpuRowRemapFailed.md) |
| GpuThrottled | warning | A GPU slows itself down | [GpuThrottled](GpuThrottled.md) |
| GpuMemoryFull | warning | A GPU's memory is almost full | [GpuMemoryFull](GpuMemoryFull.md) |
| GpuAllocatedIdle | info | A pod holds a GPU but does not use it | [GpuAllocatedIdle](GpuAllocatedIdle.md) |
