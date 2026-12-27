# Install LLM Fleet Monitor on Debian: Bare Metal, VM or Proxmox LXC

Installation, configuration, service management, and validation guide

_Sections 3 and 4 are only for creating a Proxmox VE 9.1 container. On a Debian machine you already have, bare metal or a VM, start at section 5; everything from there on is the same._

## 1. Purpose and Scope
LLM Fleet Monitor is a small, dependency-free Python tool for answering one operational question quickly: which local AI inference hosts are running what right now. This guide documents how to install and run it on a Debian machine or inside a Proxmox VE 9.1 Linux Container, using only the operating system packages required for Python, Git, networking, and service management.
The deployment described here runs the monitor as its own system user, keeps the optional dashboard on localhost by default, and uses read-only network probes against Ollama and Wyoming protocol services. No monitored inference host needs an agent, SSH access, or file changes.
## 2.Application Summary
LLM Fleet Monitor ships as two Python scripts:
* llm-fleet-monitor.py — the command-line probe. It reads a host list (the dashboard's, or a CSV), probes all endpoints concurrently, and prints either a readable report or JSON output.
* gui.py — an optional lightweight web dashboard. It polls the probe every 10 seconds and renders live host cards in a browser. Its hosts are managed on its own Hosts page and kept in a small SQLite file.

The tool monitors Ollama over its HTTP API, Whisper/Piper speech services over the Wyoming protocol, and llama-swap, rapid-mlx and other OpenAI-compatible runners (e.g., llama.cpp) over HTTP. It reports reachability, versions, loaded Ollama models, GPU versus CPU residency, keep-alive countdowns, downloaded model inventory, and available speech models or voices.

## 3. Recommended LXC Design (Proxmox only)
Use an unprivileged Debian-based LXC. Proxmox containers share the host kernel and are intended for lightweight Linux workloads; unprivileged containers improve isolation by mapping container root to an unprivileged host UID range.

|Setting| Required value                                  | Notes                                                                                                                |
|---|-------------------------------------------------|----------------------------------------------------------------------------------------------------------------------|
|Hostname	| llmfm	                                          | Or your preferred container hostname.                                                                                |
|Container type	| Unprivileged LXC	                               | Preferred for this read-only monitoring workload.                                                                    |
|OS template	| debian-13-standard_13.1-2_amd64.tar.zst	 | Select a downloaded Debian Trixie container template.                                                                |
|CPU	| 1 core	                                         | Sufficient for the lightweight Python probe and dashboard.                                                           |
|Memory	| 256 MB RAM, 256 MB swap	                        | The app has no third-party Python dependencies.                                                                      |
|Disk	| 8 GB	                                           | Provides room for OS packages, Git checkout, logs, and updates.                                                      |
|Network	| Static IP <your-ip-here>/24	                    | Disable the Proxmox firewall for this container.                                                                     |                                                            |
|DNS	| Use host settings	                              | In the CT wizard, keep DNS set to use the Proxmox host configuration.                                                |
|Features	| Nesting not required	                           | Enable nesting only if your broader container policy requires it; this app does not run Docker or nested containers. |

## 4. Create the LXC in Proxmox VE 9.1 (Proxmox only)
### 4.1 Create from the Proxmox web interface
0. _Make sure you already have an OS image (e.g. debian-13-standard_13.1-2_amd64.tar.zst) loaded into PVE Templates before you begin._
1. Open the Proxmox VE web interface and select the target node.
2. Select Create CT.
3. Assign hostname llmfm.
4. Use an unprivileged container and enable nesting.
5. Set root password.
6. Select the debian-13-standard_13.1-2_amd64.tar.zst template from the Proxmox VE CT templates.
7. Select where the storage resides in your PVE and set the root disk to 8 GB.
8. Allocate 1 core, 256 MB memory, and 256 MB swap.
9. Configure networking with static IPv4 <your-ip-here>/24, IPv6 static but leave other fields empty and leave the container firewall disabled.
10. Set DNS to Use host settings.
11. Start the container and open its console.

### 4.2 Optional creation from the Proxmox host CLI
Use these values for the CLI example. Adjust only the storage name, bridge, gateway, and CT ID if your Proxmox environment uses different names or numbering.
```
pct create 121 local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst --hostname llmfm --unprivileged 1 --cores 1 --memory 256 --swap 256 --rootfs local-lvm:8 --net0 name=eth0,bridge=vmbr0,ip=<your-ip-here>/24,gw=<your-ip-here>,firewall=0 --nameserver host --features nesting=1 --start 1
```
Keep firewall=0 so the container firewall remains disabled, and keep DNS configured to use the host settings.

## 5. Prepare the Operating System
Log in as root (in an LXC, on its console; elsewhere, `sudo -i` will do). The commands from here on assume a root shell. Update the base system, and install the small set of packages needed to clone the repository, run Python, and test network reachability.
```
apt update
apt full-upgrade -y
apt install -y  curl git mc htop btop sudo
timedatectl set-timezone America/Puerto_Rico
```
Confirm that Python is version 3.8 or newer (python3 -V). No pip installation, virtual environment, framework, or third-party package is required.

## 6. Install LLM Fleet Monitor
Create a dedicated system user and place the application under /opt.
```
adduser --system --group --home /opt/llm-fleet-monitor llmfm
cd /opt
git clone https://github.com/prsws/llm-fleet-monitor.git
chown -R llmfm:llmfm /opt/llm-fleet-monitor
cd /opt/llm-fleet-monitor
```

## 7. Configure the Host List
**With the dashboard (sections 9 and 10), skip this section:** it starts with an empty list, and you add hosts on its Hosts page. It does not read CSV files.

To use only the command-line probe, write a CSV file with one row per service endpoint. The `kind` column says what each one is: `llama-swap`, `ollama`, `openai`, `rapid-mlx`, `whisper` or `piper`.
The sort column must not be empty and controls the dashboard's display order (ties are broken by `endpoint`, never `hostname`). Dashboard card element ids are likewise derived from `endpoint` and provider, not `hostname` — `hostname` is a free-text, user-configurable label with no format constraints or uniqueness requirement, and may repeat across rows without causing display collisions (e.g. one physical box probed on multiple ports/providers under the same hostname label).
```
cd /opt/llm-fleet-monitor
cp example.llm-fleet.csv llm-fleet.csv
chown llmfm:llmfm llm-fleet.csv
chmod 644 llm-fleet.csv
nano llm-fleet.csv
```
Example CSV:

| sort | hostname | description           | endpoint             | kind       |
|------|----------|-----------------------|----------------------|------------|
| 10   | studio   | llama-swap            | <your-ip-here>:7999  | llama-swap |
| 20   | gpu-box  | Main Ollama box       | <your-ip-here>:11434 | ollama     |
| 30   | mini     | rapid-mlx             | <your-ip-here>:8000  | rapid-mlx  |
| 40   | mini     | Speech to text        | <your-ip-here>:10300 | whisper    |
| 50   | mini     | Text to speech        | <your-ip-here>:10200 | piper      |
| 60   | llamabox | llama.cpp on NUC      | <your-ip-here>:8080  | openai     |

Lists from before the `kind` column still work, but llama-swap needs `kind`. See README.md.

Keep the real list private, CSV or database. It contains internal hostnames, IP addresses, ports, and service roles. Both llm-fleet.csv and llm-fleet.db are in .gitignore; commit only sanitized examples.

## 8. Run the CLI Probe
Run a one-shot readable report as the dedicated service user. With the dashboard service from section 10, use its list instead: /var/lib/llmfm/llm-fleet.db.
```
sudo -u llmfm python3 llm-fleet-monitor.py llm-fleet.csv
```
Useful probe options:

|Command	|Purpose|
|---|---|
| --timeout 5	|Increase per-endpoint connect and read timeout to 5 seconds.|
| --json	|Emit the versioned JSON envelope for dashboards or monitoring systems.|
| --verbose	|Show full Whisper/Piper model and voice lists in text mode.|
| --fail-on-unreachable	|Exit with status code 1 if any endpoint is unreachable.|

## 9. Run the Optional Web Dashboard
Start the dashboard manually for initial testing.
```
cd /opt/llm-fleet-monitor
sudo -u llmfm python3 gui.py --port 8766
```
By default, the dashboard binds to 127.0.0.1:8766 and is reachable only from the machine itself. The dashboard exposes:

*	/ — full browser page with host cards.
*	/fragment/hosts — host-card fragment polled by the page.
*	/status.json — raw JSON envelope.
*	/hosts — add, change and remove hosts.

This test run keeps its list in /opt/llm-fleet-monitor/llm-fleet.db. The service below uses its own, so hosts added here don't carry over unless you copy that file.

If you need to view the dashboard from another workstation, prefer an SSH tunnel from your client to that machine rather than exposing the dashboard directly, because the app intentionally ships without authentication.
```
ssh -L 8766:127.0.0.1:8766 <user>@<monitor-ip>
```
Then open http://127.0.0.1:8766 on your workstation.

_To open the dashboard to your network, add `--host 0.0.0.0`. There is no login, and anyone who can open the page can also change the host list, so do this only on a network you trust. `--port` and `--title` change the port and the page heading. None of these need an edit to gui.py._


## 10. Create a systemd Service for the Dashboard
Create a service so the dashboard starts automatically when the machine boots.

The host list is the only thing gui.py writes to disk — probe results live in memory only, there are no log files (journald captures stdout/stderr), and the page's assets are opened read-only. The unit below reflects that: `ProtectSystem=strict` mounts the entire filesystem read-only for the service, and `StateDirectory=llmfm` makes systemd create the one writable directory, `/var/lib/llmfm`, owned by the service user. Without that line the service cannot create or change its list. It also keeps the list outside the Git checkout.
```
cat > /etc/systemd/system/llmfm.service <<'EOF'
[Unit]
Description=LLM Fleet Monitor Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=llmfm
Group=llmfm
WorkingDirectory=/opt/llm-fleet-monitor
ExecStart=/usr/bin/python3 /opt/llm-fleet-monitor/gui.py --db /var/lib/llmfm/llm-fleet.db --port 8766
StateDirectory=llmfm
StateDirectoryMode=0750
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true

[Install]
WantedBy=multi-user.target
EOF
```
Then enable it:
```
systemctl daemon-reload
systemctl enable --now llmfm.service
systemctl status llmfm.service
```
Review logs with:
```
journalctl -u llmfm.service -f
```

## 11. Optional: Cron-Friendly CLI Monitoring
If you want a simple scheduled health check, create a wrapper script that exits non-zero when any endpoint is unreachable.
```
cat > /usr/local/bin/llm-fleet-check <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /opt/llm-fleet-monitor/llm-fleet-monitor.py /var/lib/llmfm/llm-fleet.db --timeout 3 --fail-on-unreachable
EOF
chmod 755 /usr/local/bin/llm-fleet-check
```
This checks the dashboard's list. Without the dashboard, give it your CSV file instead.

Example cron entry for a five-minute check:
```
*/5 * * * * llmfm /usr/local/bin/llm-fleet-check >> /var/log/llm-fleet-check.log 2>&1
```

## 12. Network and Firewall Requirements
The machine must be able to initiate outbound TCP connections to every endpoint in the host list. Typical service ports are:
* Ollama: TCP 11434, unless customized.
* Wyoming Whisper: commonly TCP 10300.
* Wyoming Piper: commonly TCP 10200.
* OpenAI-compatible runners (llama.cpp): commonly TCP 8080, varies by runner.
* rapid-mlx: commonly TCP 8000.
* llama-swap: whatever its `--listen` option says. The model servers behind it need not be reachable.
* Dashboard: TCP 8766, only on the machine itself by default because it binds to localhost.

Basic reachability tests from the machine:
```
nc -vz <your-ip-here> 11434
curl -s http://<your-ip-here>:11434/api/version
nc -vz <your-ip-here> 10300
nc -vz <your-ip-here> 10200
nc -vz <your-ip-here> 8080
curl -s http://<your-ip-here>:8080/v1/models
```

## 13. Security Notes
* In Proxmox, use an unprivileged LXC unless you have a specific host-resource requirement.
* Do not expose the dashboard to an untrusted network without adding an external authentication and reverse-proxy layer.
* The dashboard has no login: whoever can open it can read and change the host list. It refuses forms sent from other websites, and nothing more.
* Keep the host list private because it maps internal inference services.
* Do not store secrets in it; the current probes do not require credentials.
* Restrict file permissions so only root and the llmfm user can read operational files.
* Patch the machine regularly with apt update and apt full-upgrade.

## 14. Updating the Application
Update the checked-out repository as the user that owns it (as root, git refuses with "dubious ownership"), then restart the dashboard service.
```
cd /opt/llm-fleet-monitor
sudo -u llmfm git pull
systemctl restart llmfm.service
systemctl status llmfm.service
```
The dashboard's list is in /var/lib/llmfm, so updating doesn't touch it; copy /var/lib/llmfm/llm-fleet.db to back it up.

### To 2.1, from any earlier version
The dashboard now keeps its own host list, and `gui.py --csv` is gone. **An existing service needs a change to its unit, or 2.1 will not start:** it either stops at "unrecognized arguments: --csv", or at "cannot open the host list" because the unit lets it write nothing, or only the CSV. Do this once, in place of the steps above:

1. Back up the application folder, which includes your CSV, and the unit:
   ```
   cp -a /opt/llm-fleet-monitor /root/llm-fleet-monitor.bak
   cp -a /etc/systemd/system/llmfm.service /root/llmfm.service.bak
   ```
2. See whether gui.py was edited by hand, as earlier versions needed for another address or title:
   ```
   cd /opt/llm-fleet-monitor
   sudo -u llmfm git diff
   ```
   If it was, note the values and discard the edits, or git will refuse to update. `--host`, `--port` and `--title` replace them.
   ```
   sudo -u llmfm git checkout -- gui.py
   ```
3. Get the new version:
   ```
   sudo -u llmfm git pull
   ```
4. Change the unit, `/etc/systemd/system/llmfm.service`. In `[Service]`, `ExecStart` must have `--db` and no `--csv`, and `StateDirectory` must be there. The rest can stay as it is. Leave out `--host` and `--title` unless you had changed them; `--host 0.0.0.0` opens the dashboard, and now also the editing of its list, to your whole network.
   ```
   ExecStart=/usr/bin/python3 /opt/llm-fleet-monitor/gui.py --db /var/lib/llmfm/llm-fleet.db --host 0.0.0.0 --title "My Fleet"
   StateDirectory=llmfm
   ```
5. Restart, and check that it stays up:
   ```
   systemctl daemon-reload
   systemctl restart llmfm.service
   systemctl status llmfm.service
   ```
6. Open the dashboard. The list is empty: add your hosts under "Manage hosts". Your llm-fleet.csv is neither read nor changed, so you can copy from it. In an older list without a `kind` column, the column that says `true` is the kind.
7. If you use the cron check, point it at the new list as in section 11. Otherwise it keeps checking the old CSV.

To go back, stop the service, restore both copies, then run `systemctl daemon-reload` and start it again.

## 15. Validation Checklist
* python3 --version reports Python 3.8 or newer.
* The Hosts page lists your services. (Probe only: llm-fleet.csv exists, has a header row, and each row has a valid `kind`.)
* The CLI probe produces a readable report.
* --json produces a single JSON envelope with schema_version, probed_at, and results.
* The dashboard service is active if the optional web UI is enabled.
* curl http://127.0.0.1:8766/status.json returns current status on the machine itself.
*	Expected unreachable endpoints are classified as timeout, refused, no-route, dns, auth, or protocol rather than crashing the sweep.

## 16. Running Tests

```
cd /opt/llm-fleet-monitor
python3 -m unittest
```

Tests discover automatically via `tests/test_*.py` pattern. Expect a nonzero test count in the output (e.g., "Ran 122 tests").

## 17. Troubleshooting

|Symptom	| Likely Cause	                                                                                                                          | Action                                                                                                 |
|---|----------------------------------------------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------|
|Unable to pull git repo	| Network issues or incorrect SSH key setup.                                                                                             | Ensure the machine can reach GitHub over HTTPS and that any required authentication is configured.   |
|CLI probe crashes with ImportError	| Missing Python packages or incompatible versions.                                                                                      | Review and install missing Python libraries on the machine.                                       |
|CSV rows are skipped	| The `kind` is missing or misspelled	                                                                                              | Fix the row; the warning names it. The dashboard's Hosts page refuses such entries.                    |
|Service fails with "unrecognized arguments: --csv"	| The unit is from before version 2.1	| See "To 2.1, from any earlier version" in section 14. |
|"cannot open the host list", or saving a host fails	| The service can't write to the list's directory	| Check `StateDirectory=llmfm` and the `--db` path in the unit (section 10; after an update, section 14). |
|Ollama endpoint is refused	| Ollama is not listening on the listed host and port	                                                                                   | Verify Ollama is running and reachable from the machine with curl or nc.                                   |
|DNS failure	| The machine cannot resolve the hostname	                                                                                                 | Check its DNS settings (for an LXC, in Proxmox) or use a static IP in the host list.                                   |
|Dashboard starts but browser looks unstyled	| pico.min.css or style.css is missing next to gui.py	| Restore the files from the repository. No internet access is needed.                      |
|Dashboard not reachable from another machine	| It binds to localhost by design	| Use an SSH tunnel, or start it with `--host 0.0.0.0` on a trusted network. | 
|Service fails after update	| Changed path, permissions, or Python script behavior	                                                                                  | Run the CLI manually as llmfm, then review journalctl -u llmfm.service.                  |

## 18. Operational Notes
* The monitor is read-only and does not modify the inference hosts it checks.
* A dead or slow host should not abort a sweep; it is reported as unreachable.	
* The JSON schema is versioned. Consumers should read schema_version and tolerate added fields because they're coming!
* SPILLED in Ollama output indicates a model is only partially resident in GPU memory and has fallen back to system RAM.	
* htmx (htmax.js, hx-ptag.js) and Pico.css (pico.min.css) are vendored; the page needs no internet access.