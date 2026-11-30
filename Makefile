# tradesignals developer and documentation targets.
# Run with the virtual environment active; CI uses the same targets.

PYTHON    ?= python3
MDBOOK    ?= mdbook
DOCS_ROOT := docs/guide
BOOKS     := user operator tester
BOOK      ?= user

.PHONY: help test lint format docs docs-check docs-serve clean vm-up vm-down vm-ssh vm-tunnel vm-status deploy deploy-check vm-logs vm-restart

help:
	@echo "make test        run the test suite (pytest -q)"
	@echo "make lint        ruff check + ruff format --check"
	@echo "make format      ruff format + ruff check --fix"
	@echo "make docs-check  verify the docs against the code (scripts/docs-check.py)"
	@echo "make docs        docs-check, then build all books into site/ with mdBook"
	@echo "make docs-serve  serve one book live: make docs-serve BOOK=operator"
	@echo "make vm-up       create the Linode VM and firewall (terraform apply; billable)"
	@echo "make vm-down     destroy the VM and firewall (terraform destroy)"
	@echo "make vm-ssh      open a root shell on the VM"
	@echo "make vm-tunnel   forward the admin console to http://127.0.0.1:8788"
	@echo "make vm-status   show the Terraform outputs"
	@echo "make deploy      install/update tradesignals on the VM (git HEAD, signal-only)"
	@echo "make deploy-check  dry run of make deploy (--check --diff)"
	@echo "make vm-logs     follow the container logs on the VM"
	@echo "make vm-restart  restart tradesignals on the VM"

test:
	$(PYTHON) -m pytest -q

lint:
	ruff check .
	ruff format --check .

format:
	ruff format .
	ruff check . --fix

docs-check:
	$(PYTHON) scripts/docs-check.py

docs: docs-check
	@for b in $(BOOKS); do $(MDBOOK) build $(DOCS_ROOT)/$$b || exit 1; done
	@mkdir -p site && cp $(DOCS_ROOT)/index.html site/index.html
	@echo "site/ built: index.html + $(BOOKS)"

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
COMPOSE   := docker compose -f /opt/tradesignals/docker-compose.yml

vm-up:
	$(TF) init -input=false
	$(TF) apply $(TF_VARS)

# Forget the host keys first: a new VM can reuse the address and name.
vm-down:
	-ssh-keygen -R "$(VM_IP)" >/dev/null 2>&1; ssh-keygen -R "$(VM_HOST)" >/dev/null 2>&1
	$(TF) destroy $(TF_VARS)

vm-ssh:
	$(SSH) root@$(VM_IP)

vm-tunnel:
	@echo "console at http://127.0.0.1:8788 while this runs (Ctrl+C to stop)"
	$(SSH) -N -L 8788:127.0.0.1:8788 root@$(VM_IP)

vm-status:
	$(TF) output

# Deployment: Ansible installs Docker, ships the committed source (git HEAD),
# builds the image on the VM and runs it signal-only. Secrets: deploy/vm.env.
# Extra ansible-playbook arguments: make deploy ARGS='-e ts_symbols=AAPL,MSFT'

deploy:
	$(PLAYBOOK)

deploy-check:
	$(PLAYBOOK) --check --diff

vm-logs:
	$(SSH) root@$(VM_IP) '$(COMPOSE) logs -f --tail=200'

vm-restart:
	$(SSH) root@$(VM_IP) 'systemctl restart tradesignals && $(COMPOSE) ps'
