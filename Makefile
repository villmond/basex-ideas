CONFIG ?= config.yaml
RUN = uv run python ted_basex.py -c $(CONFIG)

.DEFAULT_GOAL := help
.PHONY: help install check ingest nondestructive-ingest query count-sdk total-count metadata show-meta index-info optimize clean

# Self-documenting help: every target followed by "## description" is listed,
# lines starting with "##@" start a new section.
help: ## Show this help
	@awk 'BEGIN { FS = ":.*## " } \
	  /^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5); next } \
	  /^[a-zA-Z_-]+:.*## / { printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)
	@printf "\nVariables: CONFIG=<file> (default: config.yaml)\n"
	@printf "\nExamples:\n"
	@printf "  make check\n"
	@printf "  make ingest MONTHS=\"2026-1 2026-2\"\n"
	@printf "  make nondestructive-ingest MONTHS=\"2026-3\"\n"
	@printf "  make query NAME=\"SAS SUD SERVICE SAS\" FORMAT=ttl OUT=sas.ttl\n"
	@printf "  make count-sdk SDK=eforms-sdk-1.13\n"
	@printf "  make show-meta DOC=00070581-2026\n"
	@printf "  make index-info CONFIG=other-config.yaml\n\n"

##@ Setup
install: ## Install dependencies (uv sync)
	uv sync

check: install ## Test connectivity: server reachable, credentials valid, database and index status
	@$(RUN) check

##@ Load
ingest: install ## Download, extract and load packages; recreates DB, indexes, metadata. MONTHS="2026-1 2026-2"
	@test -n "$(MONTHS)" || (echo "Usage: make ingest MONTHS=\"2026-1 2026-2\"" && exit 1)
	$(RUN) ingest $(MONTHS)

nondestructive-ingest: install ## Add packages to the existing DB (created if missing); same-name notices replaced. MONTHS="2026-3"
	@test -n "$(MONTHS)" || (echo "Usage: make nondestructive-ingest MONTHS=\"2026-3 2026-4\"" && exit 1)
	$(RUN) nondestructive-ingest $(MONTHS)

##@ Query
query: install ## Organizations by exact name (case-insensitive). NAME="..." [OUT=file] [FORMAT=xml|ttl]
	@test -n "$(NAME)" || (echo "Usage: make query NAME=\"Company\" [OUT=file] [FORMAT=xml|ttl]" && exit 1)
	$(RUN) query "$(NAME)" $(if $(OUT),-o "$(OUT)") $(if $(FORMAT),-f $(FORMAT))

count-sdk: install ## Notices per eForms SDK version. [SDK=eforms-sdk-1.13] (omit to list all)
	$(RUN) count-sdk $(if $(SDK),"$(SDK)")

total-count: install ## Total number of XML documents in the database
	$(RUN) total-count

##@ Metadata
metadata: install ## Rebuild per-document metadata (publication date, OJS, notice publication number, ...)
	$(RUN) metadata

show-meta: install ## Show metadata of a document. DOC=<db path | notice publication number>
	@test -n "$(DOC)" || (echo "Usage: make show-meta DOC=<db path | notice publication number>" && exit 1)
	$(RUN) show-meta "$(DOC)"

##@ Indexes
index-info: install ## Show index status (uptodate) and index options
	$(RUN) index-info

# Rebuilds with the configured options (text index on *:Name,*:CustomizationID;
# full-text index on *:Name). Use after changing index options or if index-info
# reports "uptodate: false".
optimize: install ## Rebuild all indexes of the existing database (keeps documents and metadata)
	$(RUN) optimize

##@ Maintenance
clean: ## Remove tmp/ and .venv/
	rm -rf tmp .venv
