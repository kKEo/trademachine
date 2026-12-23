# Deploying to a Linode VM

This chapter runs tradesignals on its own small server: one Linode VM behind a firewall, created with Terraform, set up with Ansible and running the Docker image under systemd. The deployment is **signal-only** (it never passes `--execute`), keeps the SQLite database across redeploys and starts the admin console, which you open through an SSH tunnel.

## What gets built

| Piece | Where | What it does |
|---|---|---|
| VM | `terraform/main.tf` | Ubuntu 24.04, `g6-standard-1` in `de-fra-2` by default |
| Firewall | `terraform/main.tf` | Drops all inbound traffic except SSH (port 22) from your address. The console port is never opened. |
| DNS | `terraform/main.tf` | An A record `tradesignals.wsze.online` in the existing Linode DNS zone (`domain` and `subdomain` variables) |
| Docker | `ansible/roles/base` | Docker CE and the Compose plugin from Docker's apt repository, log rotation, automatic security updates |
| App | `ansible/roles/tradesignals` | Ships the committed source, builds the image on the VM, runs it with Compose under `tradesignals.service` |

On the VM:

| Path | Content |
|---|---|
| `/opt/tradesignals/src` | The source of the deployed commit; `.revision` holds its hash |
| `/opt/tradesignals/tradesignals.env` | Your `deploy/vm.env`, mode 600 |
| `/opt/tradesignals/docker-compose.yml` | Generated from `ansible/roles/tradesignals/templates/docker-compose.yml.j2` |
| `/var/lib/tradesignals` | Mounted at `/data` in the container: `tradesignals.db` |

The container uses host networking. The console binds to `127.0.0.1` inside the container, so it listens on the VM's own loopback and nowhere else. The container runs as the image's unprivileged `app` user (uid 10001), with a read-only root filesystem and no Linux capabilities.

## Requirements

- Terraform 1.5 or newer, Ansible (ansible-core 2.15 or newer), `ssh` and `curl` on your machine.
- A Linode personal access token with read/write scopes in `.linode-cli-token` at the repository root (gitignored). Terraform reads it from there; `linode_token` in `terraform.tfvars` is only a fallback.
- An SSH key pair. `make` uses `~/.ssh/id_rsa_linode`; set `SSH_KEY=path` to use another one. Its public half goes into `terraform.tfvars`.
- Alpaca paper keys (or an XTB demo account) for the market data.

## First deployment

```bash
umask 077                     # files created below hold secrets: readable by you only
cp terraform/terraform.tfvars.example terraform/terraform.tfvars   # root password, SSH public key
make vm-up                    # creates the VM, firewall and DNS record (billable)
cp deploy/vm.env.example deploy/vm.env                             # broker keys, risk limits, console token
git commit ...                # the deployment ships git HEAD, not the working tree
make deploy                   # installs Docker, builds the image, starts the service
make vm-tunnel                # then open http://127.0.0.1:8788
```

`make vm-up` passes your current public address as `operator_ipv4_cidr`, so SSH is allowed only from there. When your address changes, run `make vm-up` again; it updates only the firewall rule.

The first `make deploy` takes a few minutes (Docker install and image build). Later runs only change what changed. A second run with nothing new reports `changed=0`.

## What the VM runs

The command line comes from `ansible/group_vars/all/vars.yml`:

| Variable | Default | Flag |
|---|---|---|
| `ts_data` | `alpaca` | `--data` |
| `ts_symbols` | `AAPL,AKAM,NET,FSLY` | `--symbols` |
| `ts_strategy` | `sma_cross` | `--strategy` |
| `ts_broker` | empty | `--broker`, positions only: there is no `--execute` |
| `ts_timeframe` | empty | `--timeframe` |
| `ts_verbose` | `false` | `--verbose` |
| `ts_console_port` | `8788` | `--console-port`, must match `CONSOLE_PORT` in `deploy/vm.env` |

`--console` is always on, which implies `--db`; the compose file sets `TRADESIGNALS_DB=/data/tradesignals.db`. Edit `vars.yml` for a permanent change, or override one run:

```bash
make deploy ARGS='-e ts_symbols=AAPL,MSFT -e ts_strategy=rsi_reversion'
```

## The environment file

`deploy/vm.env` (gitignored) holds the same variables as `.env.example`; see [Configuration reference](configuration.md). The container gets them from Docker Compose, not from python-dotenv, so:

- keep comments on their own lines (Compose does not strip every inline comment the way python-dotenv does);
- wrap a value that contains `$` in single quotes, or Compose expands it.

Before it touches the VM, `make deploy` refuses a file that sets `ALPACA_PAPER` or `XTB_DEMO` to anything but true, a `CONSOLE_TOKEN` shorter than 32 characters, or a `CONSOLE_PORT` other than `ts_console_port`. An empty `CONSOLE_TOKEN` gives a read-only console.

## Day to day

| Command | Does |
|---|---|
| `make deploy` | Deploys the current commit. Prints a warning when the working tree has uncommitted changes, which are not deployed. |
| `make deploy-check` | Dry run (`--check --diff`). Useful once Docker is installed; on a fresh VM it stops at the Docker install. |
| `make vm-logs` | Follows the container log (the engine logs to stdout) |
| `make vm-backup` | Copies the database to `backups/` on your machine; see [Backup and restore](../operate/operations.md#backup-and-restore) |
| `make vm-restart` | Restarts the service: `docker compose down`, then `up -d` |
| `make vm-tunnel` | Forwards the console to `http://127.0.0.1:8788` until you press Ctrl+C |
| `make vm-ssh` | Root shell on the VM |
| `make vm-status` | Terraform outputs: address, DNS name, SSH and tunnel commands |
| `make vm-down` | Deletes the VM, firewall and DNS record, and everything stored on the VM, including the database |

An update is a commit followed by `make deploy`. The image is tagged with the commit hash; images of older commits are removed after the new one starts. To update only the secrets, edit `deploy/vm.env` and run `make deploy`: the service restarts with the new file.

Docker restarts the container when it fails (`restart: on-failure`): a lost price stream, a crash or a failed start. After a deliberate stop, the kill switch included, it stays stopped until you run `make vm-restart`. Rebooting the VM, restarting or upgrading Docker, and a `make deploy` that changes something also start it again, because systemd starts the service. Container logs rotate at 20 MB, five files.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `UNREACHABLE`, `Permission denied (publickey)` | Wrong key: set `SSH_KEY`, or check `ssh_public_key` in `terraform.tfvars`. |
| `UNREACHABLE`, timeout | Your address changed: run `make vm-up` to update the firewall. |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` | A new VM reused the address. Compare `ssh-keyscan -t ed25519 <ip> \| ssh-keygen -lf -` with the key Linode shows for the VM, then `ssh-keygen -R <ip>`. `make vm-down` removes the entries itself. |
| `deploy/vm.env must keep ALPACA_PAPER and XTB_DEMO true ...` | The safety check above refused the file. |
| Container restarts in a loop | `make vm-logs`. Usually missing or wrong broker keys in `deploy/vm.env`, or a price stream that keeps failing. |
| The console is unreachable and `docker ps` shows no container | Someone used the kill switch or stopped it. `make vm-logs` shows which; `make vm-restart` starts it. |
