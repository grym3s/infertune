# Windows beta acceptance record

RadeonTune for Windows remains **beta**. The source and fake-binding tests are
development evidence only. Record real Windows and AMD GPU receipts below
before changing that label or making a production claim. Use a clean Windows
installation and identify the exact release artifact under test.

| Gate | Required observation | Result | Artifact link |
|---|---|---|---|
| Environment | Windows edition/build, package version, source commit, AMD GPU model, PCI ID, driver and ADLX DLL versions | Pending | — |
| Package integrity | Manifest, checksums, dependency lock, and installed release match | Pending | — |
| SCM start | `tunerd` moves StartPending → Running only after IPC accepts `hello`; startup failure reaches Stopped with a nonzero code | Pending | — |
| SCM stop | StopPending → Stopped closes an active subscription and event loop; restart answers `hello` again | Pending | — |
| Pipe access | `\\.\pipe\tunerd` exists; its DACL admits LocalSystem, Administrators, and the intended RadeonTune users, and denies an unrelated user | Pending | — |
| Install | Clean install creates only the owned service, release paths, shortcut, and state paths; GUI and CLI connect | Pending | — |
| Upgrade | Versioned upgrade changes `current`, updates service command, starts, and passes pipe health | Pending | — |
| Rollback | Deliberate health failure restores the previous junction and service command, then the previous version answers pipe health | Pending | — |
| Uninstall | Normal and `-KeepData` paths are idempotent and leave unrelated services, groups, and files intact | Pending | — |
| Discovery | ADLX enumerates the physical AMD GPU, and missing or unsupported capabilities show a specific reason | Pending | — |
| Telemetry | Repeated live temperature, power, clocks, fan, and usage readings carry availability and a verification time; unsupported fields stay unknown | Pending | — |
| Tuning | Representative supported power, clock, voltage, and fan operations validate, apply, and read back on the physical GPU | Pending | — |
| Reset | Return to factory state is read back and fan safety is observed after clean stop and failure recovery | Pending | — |
| Recovery | Service restart, client reconnect, active subscription shutdown, and safe state recovery are observed | Pending | — |

Attach command output, SCM Event Log entries, pipe ACL output, IPC transcripts,
screenshots, and hardware telemetry with timestamps and artifact hashes. Mark a
gate passed only when its artifact link points to the observed run. A skipped or
failed physical gate leaves Windows in beta.
