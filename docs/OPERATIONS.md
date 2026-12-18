# Everyday operations: experiments, workers and projects

[简体中文](OPERATIONS.zh-CN.md) · [Back to installation](../README.en.md)

This guide covers the desktop code in this repository. Start ordinary work through ExLab Center and ExLab Worker. Older terminal entries remain for compatibility and diagnosis. For mobile access, update the controller and follow the [mobile guide](../mobile/README.md).

## Enable a previously disabled GPU

On the compute machine, open **Experiment Worker → 显卡设置 (GPU settings)**, select the GPU by UUID, and click **检查并启用所选显卡 (Check and enable selected GPU)**. Update the worker to 0.4.4 or newer if this control is missing. The check uses existing pinned training images and validates the actual CUDA UUID and a matrix calculation. All matching environments must pass before the original configuration is backed up and the card is enabled. Other cards, projects and node resource budgets are preserved.

Wait for local experiments, queued work and uploads to finish first. An idle running agent stops and resumes automatically after either success or a failed check; an agent that was already stopped remains stopped. Failures leave the GPU disabled and show their cause. A GPU with no matching verified runtime needs environment preparation first. After reconnecting, reload resource settings in the controller and check node concurrency, CPU and RAM budgets before running multiple experiments. Installing an update alone continues to preserve the user's GPU selection.

## Open, close a window, or stop a service

| Goal | Control | Effect |
|---|---|---|
| Open the controller | Experiment Center shortcut or tray | Reopens the same service and experiment history |
| Put the window away | Close the application window | Background work continues; reopen through the tray or application |
| Exit the controller completely | Center tray menu → Exit | Stops the local controller service and closes its dedicated experiment window; remote experiments continue |
| Exit the worker completely | Worker tray menu → Exit | Requests cooperative experiment stops, waits for execution to stop, then exits the agent and client; algorithms without native resume cannot promise recovery |
| Stop accepting new experiments | Controller → Compute → Pause accepting work | Current experiments continue; new assignments/starts pause |
| Stop the controller | Experiment Center stop control | Controller operations become unavailable; already running worker Docker experiments continue |
| Deactivate compute and release memory | Worker window or tray → 停用并释放 Docker / WSL | Saves and stops local experiments, stops both verified ExLab registries, then closes Docker and WSL. Other containers are listed for explicit confirmation; only approved IDs can be stopped. Incomplete release is shown explicitly. Center, container data and images remain; algorithms without native resume may not recover |
| End an experiment | Experiment detail controls | Uses that project's supported stop/cancel behavior |

Before shutdown or upgrade, finish tasks and pending uploads. Stopping the agent does not mean all training containers have ended.
The single deactivation button handles both stopping and resource release; click it again after deactivation to retry release. Other Ubuntu sessions require confirmation before closing. Declining leaves WSL running and explicitly reports that its memory was not released. Other running containers or compute agents block closing their runtime, and other WSL distributions remain available.
Tray exit shows progress and keeps the client available if shutdown cannot be confirmed. Pending reports and files remain on the worker for synchronization after the next start. The automatic resource-release preference applies only to client exit, not the explicit deactivation button. Automatic exit preserves other Ubuntu sessions.
Windows sleep, logout, Docker exit, WSL shutdown or power-off can affect training. Background application operation does not remove these dependencies.

From the Ubuntu worker package directory:

    bash Worker-Status.sh
    bash Client-Worker.sh logs
    bash Stop-Worker.sh
    bash Start-Background-Worker.sh

The installer prefers a user-level systemd service and otherwise uses a detached process. It does not change system lingering policy.
Running without login requires the machine's user-service, Docker and GPU conditions to be configured accordingly. Windows login startup applies only after that Windows user logs in.

## What belongs to an algorithm project?

An **algorithm project** records code, data, invocation settings and reusable experiment presets. An **experiment** runs one project version with one concrete parameter set.

1. Open **Algorithm Projects → Import algorithm** and choose the original root folder.
2. Review the detected entry, fixed parameters, experiment presets, datasets and dependencies. Discovery does not execute source.
3. Save and review the selected-file preview, then publish.
4. Deploy from the project card to selected workers and wait for installation.
5. Choose Create experiment, select a preset, edit parameters if needed, and submit.

For parameter-only changes, create another experiment. For changes to code, data, dependencies or invocation, publish and deploy another project version.
Submitted experiments retain their original version. Editing local source does not silently replace code in a running task.

Ordinary use does not require editing JSON files. The page's advanced settings correspond to:

| Purpose | External configuration |
|---|---|
| Code, datasets, extra dependencies and budgets | project.json |
| Original entry, fixed parameters, argument bindings, log rules and native resume | harness.json |
| Separate experiment parameter sets | experiments/*.json |

Drafts live separately under the controller's data directory; the harness is not written into the original algorithm folder.
Errors appear in the import page and can be corrected before retrying. Scanning and packaging run in the background while existing experiments remain available.
A browser on another computer uses project ZIP upload; original-folder selection is limited to the controller computer.

Concrete example: [Review the original SASRec arguments and dataset](EXTERNAL-HARNESS.md).

## Logs, metrics and resume

Experiment details show console output and returned files. External parsing rules can turn an algorithm's existing logs into metrics; labels should reflect what those logs actually mean.
For example, identical validation/test HIT@10 output must not automatically be labeled as a test-only metric.

Use the original algorithm's existing capability:
- Native resume entry: configure its checkpoint/arguments and verify it before using recovery.
- Model weights only: model download remains useful, but does not imply optimizer/RNG/training-state recovery.
- No resume: training and output collection still work; interrupted experiments start again.

The example **E:/PythonProjects/SASRec_Original** lacks complete native training resume, so recovery is unavailable. The old adapter for another implementation with the same name does not change that fact.

## Resources and networking

New projects allow GPU sharing. External programs using a GPU do not themselves prevent admission. Validate a short experiment, then edit node/GPU concurrency, CPU/RAM budgets and VRAM headroom under **Compute → Resource settings**. Single experiments and matrices can override their resources and sharing mode. Exclusive use applies only to experiments managed by this software.

GPUs share the node's system RAM budget. Two jobs requesting 7 GiB and 6 GiB need a budget of at least 13 GiB. The Compute page shows how much RAM another job can request. The worker checks both the remaining budget and available host memory after reserving room for running jobs to grow. Verified resident anonymous memory from local Docker cgroup v2 counters counts only once. If attribution fails, the worker reserves the full request. VRAM checks remain per GPU.
Upgrades preserve existing settings; a node previously limited to one experiment can now be adjusted in the form. Offline updated nodes receive saved settings after reconnecting, with applied status shown after acknowledgement. Lower limits do not stop running experiments. Remote resource settings require both Center and Worker 0.4.3 or newer.
Multi-GPU execution of a single experiment and automatic fastest-allocation selection are not implemented. Free VRAM is not free compute.

A pairing address must be reachable from the worker; a remote computer's localhost is that computer itself. Update connection settings when the controller address/port changes.
If Windows Firewall blocks a worker, the controller package's **Allow-Worker-Connections.cmd** can allow the saved controller port from that specific worker IPv4 address. It requires elevation and does not change campus/VPN routing.

Workers may continue assigned tasks whose code, data and images are already cached during a temporary controller outage. They report records/files after reconnecting.
An offline worker does not silently cause a duplicate copy of its experiment to run elsewhere.

## Upgrade, backup and removal

### Windows: check, download and install in the application

Available in Experiment Center and Experiment Worker from **0.3.0-rc.2**. Each application updates its own role; update both if both are installed on the same computer.

**Update each application independently while Docker experiments continue.** Windows Center, Windows Worker and Ubuntu Worker hand off only management processes during manual and automatic updates. Durable queues and pending transfers resume after restart. Worker uses this admission policy from 0.5.10; older entries may still require an initial manual management handoff using the new package.

1. Open the application's status window or tray menu and choose **Check for updates**. The update window shows your current version, the available version and its release notes.
2. Choose **Download update** to download only, or **Download and queue installation**. The application retrieves the same-role Windows `Setup.exe` from [this project's GitHub Releases](https://github.com/Pencilfinely/exlab/releases) and verifies its published size and SHA-256.
3. Install while Docker experiments run. Only ongoing local client operations, environment preparation and project configuration writes delay the handoff. Updates preserve Docker and WSL resources and do not require queues or pending transfers to finish.
4. Queue installation once. It downloads, hands off management and installs automatically. Closing the view or restarting the client retains the request. Errors retry with backoff; cancel before installation handoff if needed.
5. Once the service/agent has stopped safely, the old client exits, the installer completes the upgrade automatically and launches the new client. Data-directory selection, Windows Ubuntu distribution, node configuration and preferences are retained. A running worker resumes after updating; a stopped worker follows the optional compute startup preference.
6. Open the updated application, verify its version, experiment history and worker identity, then resume accepting work.

Both automation preferences default to off. **Automatically enable compute after starting the client** is separate from Windows login startup: it prepares Docker and starts the existing worker when the client next opens. Manual deactivation lasts for the current session. **Automatically check, download and queue updates** checks on startup and hourly thereafter, downloads and waits for safe installation. Disabling it cancels pending automatic requests while retaining manual ones. Checking or downloading alone does not install when automatic updates are off. Queued installation does not stop active experiments or change acceptance mode.

Successful installation schedules deletion of that standard-named installer after its process exits, with identity, size and SHA-256 checks. Failed installations retain the package; locked files retry later. Other downloads and experiment data are retained. Preview builds accept newer preview and stable releases; stable builds accept stable releases only. The release metadata and installers must be reachable from the computer through GitHub. SHA-256 detects a download that differs from the published checksum; installers are not code-signed.

### First upgrade from an older version, Ubuntu and manual installation

Ubuntu 0.5.9 and later use the project's GitHub `ubuntu-worker-x64.zip` and `SHA256SUMS.txt`. Download and extract a package containing the new updater once when upgrading an older installation, then run `bash Update-Worker.sh --service-root /path/to/original/client`. From 0.5.10, the command hands off management while Docker experiments continue. The original running/stopped choice, configuration, GPU policy, Docker endpoint, queues and data are retained. A foreground-only node must first exit its old management agent and install the background service with the original configuration.

After installation, use the stable `/path/to/original/client/Update-Worker.sh`: no arguments checks/downloads/installs; `--check` only checks; `--status` reads saved state; `--auto enable` opts into hourly checks and safe updates through a systemd user timer; `--auto disable` opts out. Automatic updates default off. Waiting installations retry every minute, failures back off, and interrupted handoffs resume. Multiple nodes need separate original service directories and get separate timers. Without a systemd user session, the manual command still supports detached workers. Login/logout/reboot availability follows the existing user session/linger configuration. Ctrl+C preserves the manual update's cache and state; repeat the same command to continue. `--run-existing` retains the old foreground launcher. Updates never rebuild training images or re-pair a node.

**0.3.0-rc.1 and earlier have no Check for updates entry.** Download the current version manually once; future Windows releases can then use the application workflow above. Ubuntu versions before 0.5.9 need this initial manual download too. Use this procedure for manual Windows upgrades as well:

Opening a newer client does not update an already running backend. If it still
connects to an rc.1 worker or controller, the safe-stop check can time out because
that backend does not support the request. Waiting for synchronization will not
resolve this. Stop the old backend, exit the tray client, then run the downloaded
installer as below. After installing a worker, choose **Start background agent**
to run the new software with the existing node configuration.

1. Hand off only the old management process. In the new Ubuntu package, run `bash Client-Worker.sh stop-for-update --service-root /path/to/original/client` and wait for `running: false`. Retain the configuration and data directory; do not use `shutdown` or `deactivate` for an update handoff.
2. Exit the old same-role client after its management service stops. A foreground agent can exit with Ctrl+C while Docker containers continue. Older Windows tray Exit may stop experiments: keep its Ubuntu terminal open through migration and close only the old ExLabWorker.exe/ExperimentWorker.exe UI process in Task Manager after confirming the management agent stopped. Preserve Docker Desktop and wsl.exe processes.
3. Back up controller and worker data directories.
4. Install the new package for the same role. Select the original controller directory and original Windows Ubuntu distribution. A unique existing node configuration is reused automatically; choose by node name/path when several are found.
5. Verify experiment history, node identity and project status, then resume accepting work.

Updating a web page alone cannot upgrade an old worker's distribution protocol. Upgrade that computer's worker application when the project card requests it.
Do not run two agents with one identity. Windows **Update-Worker.cmd** remains the foreground configuration-reuse entry for downloaded packages. Ubuntu **Update-Worker.sh** checks, downloads and installs from 0.5.9 onward; use `--run-existing` for the legacy foreground behavior.

Replacing/removing application files and deleting experiment data are separate actions. Keep backups before deciding whether to remove data. Do not delete Docker virtual disks to perform an application upgrade.

## Troubleshooting

| Symptom | Next step |
|---|---|
| Worker still preparing | Open application logs; initial image downloads can take time |
| Ubuntu not found | Finish WSL2 Ubuntu installation, create its normal user and select that distribution |
| Docker missing inside WSL | Start Docker Desktop and enable WSL Integration for the selected Ubuntu |
| Docker itself cannot start | Restore Docker Desktop first; do not reset/delete stored images, volumes or virtual disks |
| Missing Python/Git or system prerequisites | Follow the worker dependency checks; interactive sudo installation cannot complete inside a hidden background process |
| Pairing fails | Check the worker-visible address, port, firewall and private-network route |
| Incomplete parameter discovery | Complete fixed parameters, argument bindings or config templates in the page; discovery does not run source to guess dynamic values |
| Project dependency errors | Correct module names and exact package versions in the import configuration, then publish again |
| Experiment stays queued | Check worker connectivity, project installation and resource budgets |
| Task complete but files missing | Wait for pending uploads to reach zero, then refresh details |
| Old agent already running | Stop its original entry and reuse its configuration rather than creating another identity |
| No Check for updates entry | Install 0.3.0-rc.2 or later manually; Ubuntu workers use the package/script procedure |
| Update check or download fails | Check access to GitHub Releases and try again; manual same-role installation remains available |
| Update size or checksum does not match | Do not run that download; retry and use the checksum published with the intended release |
| Update is downloaded but installation is blocked | It waits for current local preparation or configuration writes, not Docker experiments or queued transfers. Inspect the queue reason; old entries need one manual management handoff |
| Center cannot confirm a worker is idle | Current Center permits remote experiments, disconnected nodes and queued transfers. Stop an older local management service and install the new version using the original data directory |
