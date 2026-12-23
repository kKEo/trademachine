# tradesignals developer and documentation targets.
# Run with the virtual environment active; CI uses the same targets.

PYTHON    ?= python3
MDBOOK    ?= mdbook
DOCS_ROOT := docs/guide
BOOKS     := user operator tester
BOOK      ?= user

.PHONY: help test lint format lock lock-upgrade vm-backup docs-site docs docs-check docs-serve clean vm-up vm-down vm-ssh vm-tunnel vm-status deploy deploy-check vm-logs vm-restart

help:
	@echo "make test        run the test suite (pytest -q)"
	@echo "make lint        ruff check + ruff format --check"
	@echo "make format      ruff format + ruff check --fix"
	@echo "make lock        update requirements*.lock after editing pyproject.toml (needs uv)"
	@echo "make lock-upgrade  move every locked dependency to its newest version"
	@echo "make docs-check  verify the docs against the code (scripts/docs-check.py)"
	@echo "make docs        docs-check, then build all books into site/ with mdBook"
	@echo "make docs-site   build everything and serve it at http://127.0.0.1:8790, home page included"
	@echo "make docs-serve  serve one book live: make docs-serve BOOK=operator"
	@echo "make vm-up       create the Linode VM and firewall (terraform apply; billable)"
	@echo "make vm-down     destroy the VM, its firewall and its database (terraform destroy)"
	@echo "make vm-ssh      open a root shell on the VM"
	@echo "make vm-tunnel   forward the admin console to http://127.0.0.1:8788"
	@echo "make vm-status   show the Terraform outputs"
	@echo "make deploy      install/update tradesignals on the VM (git HEAD, signal-only)"
	@echo "make deploy-check  dry run of make deploy (--check --diff)"
	@echo "make vm-logs     follow the container logs on the VM"
	@echo "make vm-backup   copy the VM's database to backups/ on this machine"
	@echo "make vm-restart  restart tradesignals on the VM"

test:
	$(PYTHON) -m pytest -q

lint:
	ruff check .
	ruff format --check .

format:
	ruff format .
	ruff check . --fix

# The lock files pin every dependency by hash: requirements.lock is what the container image
# installs, requirements-dev.lock adds the test tools for CI. Existing pins are kept.
LOCK = uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes --quiet \
	--custom-compile-command "make lock" --extra alpaca --extra console --extra tui $(LOCK_ARGS)

lock:
	@command -v uv >/dev/null || { echo "uv is missing; install it (https://docs.astral.sh/uv/) and run make lock again"; exit 1; }
	$(LOCK) -o requirements.lock
	$(LOCK) --extra dev -c requirements.lock -o requirements-dev.lock

lock-upgrade:
	$(MAKE) lock LOCK_ARGS=--upgrade

docs-check:
	$(PYTHON) scripts/docs-check.py

docs: docs-check
	@for b in $(BOOKS); do $(MDBOOK) build $(DOCS_ROOT)/$$b || exit 1; done
	@mkdir -p site && cp $(DOCS_ROOT)/index.html $(DOCS_ROOT)/404.html site/
	@echo "site/ built: index.html + $(BOOKS)"

docs-site: docs
	@echo "http://127.0.0.1:8790 (Ctrl+C to stop)"
	@$(PYTHON) -m http.server 8790 --bind 127.0.0.1 --directory site

docs-serve:
	$(MDBOOK) serve $(DOCS_ROOT)/$(BOOK) --open

clean:
	rm -rf site .pytest_cache .ruff_cache

# Infrastructure: one Linode VM behind a firewall, see terraform/.
# Needs terraform/terraform.tfvars (copy terraform.tfvars.example). SSH is only
# allowed from the address you run `make vm-up` from; run it again if it changes.

TF       := terraform -chdir=terraform
SSH_KEY  ?= ~/.ssh/id_rsa_linode
SSH      := ssh -i $(SSH_KEY) -o IdentitiesOnly=yes
MY_IP     = $(shell curl -fsS https://whatismyip.akamai.com)
VM_IP     = $(shell $(TF) output -raw public_ip)
VM_HOST   = $(shell $(TF) output -raw fqdn)
TF_VARS   = -var 'operator_ipv4_cidr=$(MY_IP)/32'
PLAYBOOK  = cd ansible && ansible-playbook -i "$(VM_IP)," site.yml --private-key $(SSH_KEY) $(ARGS)

vm-up:
	$(TF) init -input=false
	umask 077 && $(TF) apply $(TF_VARS)

# Forget the host keys first: a new VM can reuse the address and name.
vm-down:
	@echo "This also deletes the database on the VM. To keep it, answer no and run: make vm-backup"
	-ssh-keygen -R "$(VM_IP)" >/dev/null 2>&1; ssh-keygen -R "$(VM_HOST)" >/dev/null 2>&1
	umask 077 && $(TF) destroy $(TF_VARS)

vm-ssh:
	$(SSH) root@$(VM_IP)

vm-tunnel:
	@echo "console at http://127.0.0.1:8788 while this runs (Ctrl+C to stop)"
	$(SSH) -N -L 8788:127.0.0.1:8788 root@$(VM_IP)

vm-status:
	$(TF) output

# Deployment: Ansible installs Podman, ships the committed source (git HEAD),
# builds the image on the VM and runs it signal-only. Secrets: deploy/vm.env.
# Extra ansible-playbook arguments: make deploy ARGS='-e ts_symbols=AAPL,MSFT'

deploy:
	$(PLAYBOOK)

deploy-check:
	$(PLAYBOOK) --check --diff

vm-logs:
	$(SSH) root@$(VM_IP) 'journalctl -u tradesignals -f -n 200'

# A consistent copy, taken while the engine runs or after it stopped. The script runs on the VM
# as the container user, so it leaves no root-owned files next to the database.
BACKUP = backups/tradesignals-$(shell date -u +%Y%m%dT%H%M%SZ).db

vm-backup: OUT := $(BACKUP)
vm-backup:
	@umask 077 && mkdir -p backups && \
	if $(SSH) root@$(VM_IP) 'setpriv --reuid=10001 --regid=10001 --clear-groups python3 - /var/lib/tradesignals/tradesignals.db' \
	    < scripts/db-snapshot.py > $(OUT).part && $(PYTHON) scripts/db-snapshot.py --check $(OUT).part; then \
	  mv $(OUT).part $(OUT) && echo "saved $(OUT)"; \
	else \
	  rm -f $(OUT).part; echo "no backup was made; check that the VM is up (make vm-status) and reachable (make vm-ssh), then try again"; exit 1; \
	fi

vm-restart:
	$(SSH) root@$(VM_IP) 'systemctl restart tradesignals && systemctl --no-pager --lines=5 status tradesignals'
