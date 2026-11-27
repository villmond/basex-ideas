CONFIG ?= config.yaml
RUN = uv run python ted_basex.py -c $(CONFIG)

.PHONY: install ingest query count-sdk total-count metadata show-meta index-info optimize clean

install:
	uv sync

# make ingest MONTHS="2024-1 2024-2"
ingest: install
	@test -n "$(MONTHS)" || (echo "Usage: make ingest MONTHS=\"2024-1 2024-2\"" && exit 1)
	$(RUN) ingest $(MONTHS)

# make query NAME="Some Company" [OUT=result.xml] [FORMAT=xml|ttl]
query: install
	@test -n "$(NAME)" || (echo "Usage: make query NAME=\"Company\" [OUT=file.xml]" && exit 1)
	$(RUN) query "$(NAME)" $(if $(OUT),-o "$(OUT)") $(if $(FORMAT),-f $(FORMAT))

# make count-sdk SDK=eforms-sdk-1.13   (omit SDK to list all versions with counts)
count-sdk: install
	$(RUN) count-sdk $(if $(SDK),"$(SDK)")

# make total-count   (number of XML documents in the database)
total-count: install
	$(RUN) total-count

# Rebuild per-document metadata (publication date, OJS, notice publication number, ...)
metadata: install
	$(RUN) metadata

# make show-meta DOC=00070581_2026.xml   or   DOC=00070581-2026 (notice publication number)
show-meta: install
	@test -n "$(DOC)" || (echo "Usage: make show-meta DOC=<db path | notice publication number>" && exit 1)
	$(RUN) show-meta "$(DOC)"

# Show index status (up to date?) and index options of the database
index-info: install
	$(RUN) index-info

# Create/rebuild all indexes of the existing database with the configured options
# (text index on *:Name,*:CustomizationID; full-text index on *:Name). Use after
# changing index options or if index-info reports "uptodate: false".
optimize: install
	$(RUN) optimize

clean:
	rm -rf tmp .venv
