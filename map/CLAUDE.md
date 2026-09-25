# RadeonTune system map

This catalog routes an editor to the source-owned contracts, runtime units,
client surfaces, delivery evidence, and first-order change impacts for
RadeonTune. The source tree remains authoritative; this map only points.

## Where things live

| Shelf | What it answers |
|---|---|
| `objects/contracts/` | Which IPC and safety rules bind every implementation? |
| `objects/runtime/` | How does the launcher, daemon, and hardware boundary fit together? |
| `objects/client/` | How do users, workload sources, profiles, and evidence interact? |
| `objects/delivery/` | What proves tests, packaging, installation, and operator claims? |
| `objects/_index.md` | Which object cards exist and how verified are they? |
| `processes/` | How does a current movement run from input to confirmed output? |
| `effects/CONTEXT.md` | Which cards and evidence move first when a source area changes? |

## Route by task

| If you are changing | Open first | Then |
|---|---|---|
| protocol or error models | `objects/contracts/ipc-contract.md` | follow its Hits list |
| tuning limits or safety behavior | `objects/contracts/safety-contract.md` | follow its Hits list |
| daemon lifecycle, state, or IPC | `objects/runtime/daemon-control-plane.md` | open `processes/start-connect-subscribe.md` |
| watchdog, runtime PM, or eviction guard | `objects/runtime/runtime-pm-and-eviction-guard.md` | open the matching safety process |
| Linux/Windows/mock hardware behavior | `objects/runtime/hardware-driver-boundary.md` | open its safety/PM connections |
| GUI, CLI, tray, or app detection | `objects/client/desktop-and-cli.md` | open start/connect or tune/read-back |
| inference workloads, profiles, or evidence | `objects/client/workload-profiles-and-evidence.md` | open `processes/benchmark-to-saved-profile.md` |
| AI/gaming/idle mode rules or controller ownership | `objects/client/mode-controller-and-ownership.md` | inspect desktop, service, and daemon read-back before changing a profile transition |
| packaging, install, upgrade, or uninstall | `objects/delivery/packaging-and-installation.md` | open `processes/package-install-uninstall.md` and release acceptance evidence |
| tests or acceptance claims | `objects/delivery/test-and-acceptance-evidence.md` | open `processes/test-and-hardware-acceptance.md` |
| an old `.worktrees/` folder | `CONTEXT.md` | check its universe before reading it |

## Product names and runtime boundaries

- **InferTune** is the owner's AMD Radeon AI workload tuning product goal.
- **RadeonTune** is this successor app, repository, and Python package name.
- **tunerd** is this app's privileged daemon. **r9700-tunerd** is the earlier
  R9700-specific implementation, presently a separate installed hardware
  owner. The installer has an explicit handover path; source and runtime state
  are not shared merely because these are one product lineage.

## The one rule

One home per fact. Cards cite source; they never become a second spec.
