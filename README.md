# BaseX ideas

Load TED monthly notice packages into BaseX and query `efac:Organization` entities.

## Setup

Requires [uv](https://docs.astral.sh/uv/). Edit `config.yaml`:

| Key | Meaning |
|---|---|
| `basex.url` | BaseX base URL (REST API at `<url>/rest`) |
| `basex.username` / `basex.password` | credentials |
| `basex.database` | database name (e.g. `ted`) |
| `basex.verify_tls` | `false` to skip TLS verification |
| `ted.package_url` | package URL template, `{month}` is substituted |
| `temp_dir` | temporary directory (contents deleted after ingestion) |
| `basex.server_temp_dir` | optional: `temp_dir` as seen by the BaseX server, for fast bulk load |
| `basex.batch_size` | notices per server-side update query when loading into an existing database and when writing metadata (default 1000; lower it on "Out of main memory") |
| `basex.meta_database` | optional: name of the metadata database (default `<database>_meta`) |
| `rdf.base_iri` / `rdf.mapping` | RDF output settings (see [RDF / Turtle output](#rdf--turtle-output)) |

```
make install
```

Run `make` or `make help` to list all targets with their parameters and examples. Every target also accepts `CONFIG=<file>` (default `config.yaml`).

Then verify the configuration:

```
make check
```

It tests the connection step by step and reports the database status:

```
Server:   https://basex.orb.local/rest
User:     admin  (TLS verification off)
Database: ted
OK    server reachable
OK    authenticated
      version: 13.0
      user: admin
      max Java heap: 2002 MB
      database exists: true
      documents: 71738
      size: 2.7 GB
      indexes up to date: true
      metadata database: ted_meta (71738 entries)
OK    database ready
```

| Result | Meaning / fix | Exit code (`ted_basex.py check`) |
|---|---|---|
| `FAIL server not reachable` | wrong `basex.url` (host/port) or BaseX not running | 2 |
| `FAIL TLS error` + `the port does not speak HTTPS` | `https://` used on a plain-HTTP port (BaseX's default `8080` is HTTP); use `http://` in `basex.url`. The check tries the `http://` URL and says whether it answers | 2 |
| `FAIL TLS error` + `certificate not trusted` | self-signed or unknown certificate; set `basex.verify_tls: false` | 2 |
| `FAIL unexpected HTTP ...` | the URL does not point to the BaseX REST API | 2 |
| `FAIL authentication rejected` | wrong `basex.username` / `basex.password` | 3 |
| `FAIL shared folder: BaseX does not see ...` | `basex.server_temp_dir` is set but the BaseX server cannot see the local `temp_dir` there (missing or wrong bind mount); see [Fast bulk load](#fast-bulk-load-via-a-shared-folder) | 4 |
| `WARN database does not exist yet` | connection is fine; run `make ingest` or `make nondestructive-ingest` | 0 |
| `WARN metadata database missing or not migrated` | connection is fine; run `make metadata` | 0 |
| `WARN indexes are not up to date` | connection is fine; run `make optimize` | 0 |

Each request times out after 10 s. `make check` fails (non-zero exit) on any `FAIL`, so it can be used in scripts or CI. Use `make check CONFIG=other.yaml` to test another configuration.

Make targets:

| Target | Purpose |
|---|---|
| `install` | install dependencies (`uv sync`) |
| `check` | test connectivity: server, credentials, database and index status |
| `ingest MONTHS="..."` | download, extract and load packages into a recreated database; creates indexes and metadata |
| `nondestructive-ingest MONTHS="..."` | same, but adds to the existing database (same-name notices replaced) |
| `query NAME="..." [OUT=...] [FORMAT=xml\|ttl]` | find organizations by name (XML or RDF Turtle) |
| `count-sdk [SDK=...]` | notices per eForms SDK version |
| `total-count` | number of XML documents |
| `metadata` / `show-meta DOC=...` | rebuild / show per-document metadata |
| `index-info` / `optimize` | show index status / rebuild indexes |
| `clean` | remove `tmp` and `.venv` |

## Ingest

```
make ingest MONTHS="2024-1 2024-2"
```

For each month it downloads `https://ted.europa.eu/packages/monthly/<month>`, extracts all `.xml` files at any nesting level (including nested archives) into one flat temp directory, drops and recreates the database, loads the files, then removes the temp directory.

Note: `ingest` recreates the database on every run, so pass all months you want in a single invocation, or use `nondestructive-ingest` to add months later.

### Adding packages to an existing database

```
make nondestructive-ingest MONTHS="2026-3 2026-4"
```

Same parameters and download/extract steps as `ingest`, but the database is kept:

- New notices are added. A notice stored under the same name (file names come from the publication number) is replaced, so re-running a month is safe and does not create duplicates. The summary line reports `added` / `replaced` / total.
- The database is created with the standard index options if it does not exist.
- Indexes are rebuilt afterwards (`OPTIMIZE ALL`; they are not updated incrementally). This takes about as long as `make optimize` on the full database.
- Metadata: entries for the loaded files are written to the metadata database (new ingest details and `ingested` time); all other entries are kept.
- With `basex.server_temp_dir`, files are loaded server-side with `db:put` (replacing same-name documents) in batches of `basex.batch_size` files, one transaction per batch; otherwise one HTTP PUT per file.

**Out of main memory.** BaseX keeps all updates of one query in memory until the query ends. The batching bounds this; if BaseX still reports `Out of main memory`, lower `basex.batch_size` (e.g. 200) or give BaseX more heap. The official Docker image reads `BASEX_JVM`, e.g. `-e BASEX_JVM="-Xmx6g"` when (re)creating the container; check the current limit with `make check` (`max Java heap`). A failed batch is rolled back; batches already loaded stay in the database. Running the same `nondestructive-ingest` again is safe: it replaces, never duplicates.

## Query

```
make query NAME="Some Company"
make query NAME="Some Company" OUT=result.xml
```

Returns every `efac:Organization` (with all child tags) where `efac:Company/cac:PartyName/cbc:Name` equals NAME, case-insensitively (whitespace normalized). Raw XML goes to stdout, and optionally to `OUT`.

Direct use: `uv run python ted_basex.py [-c config.yaml] ingest 2024-1` / `query "Name" -o out.xml`.

## Document metadata

Per-notice metadata is stored in a companion database, `<database>_meta` (e.g. `ted_meta`; override with `basex.meta_database`). It holds one small XML document per notice, stored under the same path as the notice; the notices themselves are not modified:

```xml
<doc path="00070581_2026.xml" publication-date="2026-01-30+01:00" ojs="21/2026"
     notice-publication-id="00070581-2026" month="2026-1"
     package="https://ted.europa.eu/packages/monthly/2026-1" source="2026-1/…/00070581_2026.xml"
     sha256="…" size="2826" ingested="2026-11-27T10:07:36.137Z"/>
```

| Attribute | Source |
|---|---|
| `publication-date` | `efac:Publication/efbc:PublicationDate` |
| `ojs` | `efac:Publication/efbc:GazetteID` (OJS number, e.g. `21/2026`) |
| `notice-publication-id` | `efac:Publication/efbc:NoticePublicationID` (e.g. `00070581-2026`) |
| `month`, `package` | month given to the ingest and its download URL |
| `source` | path inside the package; nested archives joined with `!` |
| `sha256`, `size` | checksum and size of the stored file |
| `ingested` | time of the ingest run that loaded the notice (one value per run) |

Designed for millions of notices:

- Lookups never load all metadata: by path directly (`db:get`), by `path`, `notice-publication-id`, `ojs` or `publication-date` through the attribute index, which is updated incrementally (`UPDINDEX`).
- All writes run in batches of `basex.batch_size` notices, one transaction each.
- `ingest` recreates both databases; `nondestructive-ingest` only writes entries for the files it loaded (other entries are kept).

```
make show-meta DOC=00070581_2026.xml    # by document path
make show-meta DOC=00070581-2026        # by notice publication number
make metadata                           # rebuild for all notices (batched)
```

`make metadata` rebuilds the notice-derived attributes for every notice, keeps stored ingest attributes, removes entries of notices that no longer exist, and compacts the metadata database. It also migrates the single-map metadata of older versions (value resource `meta/documents` in the main database) and then deletes that map; `make check` reports when a migration is pending. `nondestructive-ingest` does this automatically when the metadata database is missing or a migration is pending.

In XQuery (index-backed):

```xquery
(: notices published on a given day :)
db:attribute('ted_meta', '2026-01-30+01:00', 'publication-date')/../@path ! db:get('ted', .)

(: metadata of a notice :)
db:get('ted_meta', '00070581_2026.xml')/doc
```

## Count notices per SDK version

```
make count-sdk SDK=eforms-sdk-1.13     # number of notices with <cbc:CustomizationID>eforms-sdk-1.13</cbc:CustomizationID>
make count-sdk                         # all versions with their counts
make total-count                       # total number of XML documents in the database
uv run python ted_basex.py count-sdk eforms-sdk-1.13
```

The value must match exactly (case-sensitive), e.g. `eforms-sdk-1.13`, not `1.13`. Only the notice's root-level `cbc:CustomizationID` is counted. The lookup uses the text index (`*:CustomizationID` is included in `TEXTINCLUDE`). If it returns 0, a full scan confirms the result, so databases indexed before this option existed still give correct counts, only slower (run `make optimize` to fix that, see [Indexes](#indexes)).

## Indexes

| Index | Covers | Used by |
|---|---|---|
| Text index (`TEXTINCLUDE`) | `*:Name`, `*:CustomizationID` | exact value lookups, `count-sdk` |
| Full-text index (`FTINCLUDE`) | `*:Name` | case-insensitive organization name search (`query`) |

Attribute and token indexes are disabled. The `*:` prefix is required because the elements are namespaced (`cbc:Name`); a plain `Name` would only match elements without a namespace, and the index would be empty.

| Task | What it does |
|---|---|
| `make nondestructive-ingest MONTHS=...` | **Rebuilds** the indexes after adding documents (creates them if the database is new). |
| `make ingest MONTHS=...` | **Creates** the indexes: the database is recreated with the options above. With the shared folder they are built during creation; otherwise documents are loaded one by one and the indexes are built once at the end (`OPTIMIZE ALL`). |
| `make index-info` | Shows index status: `uptodate`, which indexes exist, include lists and related options (`casesens`, `diacritics`, `stemming`, `maxlen`, ...). |
| `make optimize` | **Rebuilds** all indexes of the existing database with the configured options, without re-ingesting, and compacts the metadata database. Documents and metadata are kept. Takes about 80 s for 71,738 notices / 2.7 GB. |

Indexes are not updated incrementally (`UPDINDEX` and `AUTOOPTIMIZE` are off), since every ingest recreates the database. Run `make optimize` when:

- `make index-info` reports `uptodate: false`, e.g. after adding documents to the database outside `make ingest` / `make nondestructive-ingest`;
- the index options in `ted_basex.py` (`ADMIN` / `OPTIMIZE`) were changed, e.g. a new element added to `textinclude`;
- the database was created by an older version of this tool (for example without `*:CustomizationID`).

## Performance

The organization query starts from the full-text index on `cbc:Name` text nodes (case-insensitive), applies an exact normalized comparison and then climbs to the parent `efac:Organization`, avoiding a full scan (about 15 ms instead of about 900 ms on 71,738 notices).

## Fast bulk load via a shared folder

Set `basex.server_temp_dir` in `config.yaml` to the location of `temp_dir` **as seen by the BaseX server**, and mount that folder into the BaseX container, e.g. with Docker/OrbStack:

```
docker run ... -v /Users/Shared/Data/Workspaces/Workspace-OP/basex-ideas/tmp:/opt/basex/import ghcr.io/basexdb/basex
```

with `temp_dir: ./tmp` and `server_temp_dir: /opt/basex/import`. Ingest then creates the database directly from that folder (indexes built during creation). If `server_temp_dir` is unset, it falls back to one HTTP PUT per file.

The mount must map the **local** `temp_dir` (as an absolute path) to `server_temp_dir` on **the BaseX server named in `basex.url`**. When switching servers (e.g. `https://basex.orb.local` vs. `http://localhost:8080`), check that the other container has the same mount, or comment out `server_temp_dir`. `make check` tests this by writing a probe file locally and asking BaseX whether it sees it. Before loading, `ingest` and `nondestructive-ingest` also verify that the server sees the same number of extracted files; otherwise they stop with an explanation, without modifying the database. The temp directory contents are cleared after ingest, but the directory itself is kept so the mount survives.

## RDF / Turtle output

```
make query NAME="Some Company" FORMAT=ttl OUT=result.ttl
uv run python ted_basex.py query "Some Company" -f ttl -o result.ttl
```

Matching organizations are converted with `rdflib` by a generic engine (`ted_rdf.py`) driven by a YAML mapping file (`rdf.mapping` in `config.yaml`). Two mappings are shipped:

- `mapping.yaml` (default): eProcurement Ontology (ePO 4.x), modelled on the official OP-TED eForms mappings ([ted-rdf-mapping-eforms](https://github.com/OP-TED/ted-rdf-mapping-eforms): `Organization`, `ContactPoint`, `Business-can` and `controlled-lists` RML files).
- `mapping-semic.yaml`: generic SEMIC/W3C vocabularies (`org`, `legal`, `locn`, `vcard`, `adms`) with a `ted:` namespace for eForms-only fields.

### ePO mapping (`mapping.yaml`)

With `rdf.base_iri: http://data.europa.eu/a4g/resource/` (the default in `config.yaml`) the IRIs follow the official pattern `{notice-id}-{VersionID}/...`, so the output links with RDF published by TED.

| eForms XML | ePO |
|---|---|
| `efac:Organization` (with `efac:Company`) | `org:Organization` `<epd:{notice-id}-{version}/Organization/{ORG-id}>` |
| `cac:PartyName/cbc:Name` (BT-500) | `epo:hasLegalName` (language-tagged via the official language table) |
| `cac:PartyIdentification/cbc:ID` (OPT-200) | `adms:identifier` → `adms:Identifier` (`skos:notation`, `epo:hasScheme`) |
| `cac:PartyLegalEntity/cbc:CompanyID` (BT-501) | `epo:hasLegalIdentifier` → `adms:Identifier` (`skos:notation`) |
| `efbc:CompanySizeCode` (BT-165) | `a epo:Business`; `epo:hasBusinessSize` → economic-operator-size authority IRI |
| `efbc:ListedOnRegulatedMarketIndicator` (BT-746) | `a epo:Business`; `epo:isListedCompany` (boolean) |
| `efac:UltimateBeneficialOwner/cbc:ID` (OPT-302) | `a epo:Business`; `epo:hasBeneficialOwner` → `person:Person` |
| `cac:PostalAddress` | `cv:registeredAddress` → `locn:Address` (`locn:fullAddress`, `locn:postName`, `locn:postCode`, `epo:hasNutsCode`, `epo:hasCountryCode` → NUTS / country authority IRIs) |
| `cac:Contact` (if it has name, e-mail, phone or fax) | `epo:hasPrimaryContactPoint` → `cv:ContactPoint` (`epo:hasContactName`, `cv:email`, `cv:telephone`, `epo:hasFax`, `epo:hasInternetAddress` = company website) |
| `efac:TouchPoint` | `cv:ContactPoint` `<…/TouchPoint/{TPO-id}>` (`dct:description`, `epo:hasInternetAddress`, `locn:address`, contact fields), plus a placeholder `<…/Organization/{TPO-id}> owl:sameAs <…/Organization/{ORG-id}>` as in the official mapping |

Address, company contact point and legal identifier IRIs use the official XPath-derived form (`…/CompanyAddress$_ContractAwardNotice1_…_Company1_PostalAddress1`).

**Verified** against the official suite's expected output for all 160 test notices of `package_eforms_sdk1.13_epo4.0` (13,108 generated triples): every generated triple is in the official output, except values where the official output keeps raw XML whitespace (leading spaces, newlines, double spaces in `fullAddress`). This engine normalizes whitespace. Not produced, because the data lives outside `efac:Organization`: `epo:hasAlias` (tenderer), `epo:hasMainActivity` / `epo:hasBuyerLegalType` (contracting party), buyer/CPB roles and UBO person details.

### SEMIC mapping (`mapping-semic.yaml`)

| eForms XML | RDF |
|---|---|
| `efac:Organization` | `org:Organization`, IRI `<base_iri>notice/<notice>/organization/<ORG-id>` |
| `cac:PartyIdentification/cbc:ID` | `org:identifier` |
| `cac:PartyName/cbc:Name` | `legal:legalName` (language-tagged) |
| `cac:PartyLegalEntity/cbc:CompanyID` | `adms:identifier` → `adms:Identifier` / `skos:notation` |
| `cbc:WebsiteURI` | `foaf:homepage` |
| `cac:PostalAddress` | `legal:registeredAddress` → `locn:Address` (`thoroughfare`, `postName`, `postCode`, `fullAddress`, NUTS and EU country authority IRIs via `adminUnitL2`/`adminUnitL1`) |
| `cac:Contact` | `ted:contactPoint` → `vcard:Kind` (`fn`, `hasEmail` mailto:, `hasTelephone` tel:, `title`) |
| `efac:TouchPoint` | `org:hasSite` → `org:Site` (same name/address/contact mapping) |
| `efbc:*Indicator`, `efbc:CompanySizeCode`, UBO, `cbc:EndpointID` | `ted:` namespace (`<base_iri>ontology#`) |

Use it with `rdf.mapping: mapping-semic.yaml` and a base IRI of your own (e.g. `http://example.org/ted/`).

### Configurable RDF mapping

Edit `mapping.yaml` (or point `rdf.mapping` to another file) to change the vocabulary, IRIs or fields. No code changes are needed.

Top-level sections:

| Section | Purpose |
|---|---|
| `namespaces` | XML prefixes usable in paths (`efac`, `cbc`, ...) |
| `prefixes` | RDF prefixes for predicates/types/datatypes, also emitted in Turtle. May use `{base}`. `rdf`, `rdfs`, `xsd` are always available |
| `maps` | Named value maps (e.g. eForms language codes → BCP 47) |
| `fragments` | Named, reusable property lists, inserted with `- include: <name>` |
| `root` | The resource created for each element matched by `select` in a query result |

A resource (`root` or a property's `object`) supports:

| Key | Meaning |
|---|---|
| `select` | (root only) path of the elements to map |
| `require` | skip the element unless this path (or any path in a list) has a non-empty value |
| `vars` | `name: path`; first value is available as `{name}` in templates (inherited by nested resources) |
| `iri` | IRI template; if a placeholder is missing the resource becomes a blank node. Omit it for a blank node |
| `types` | list of `rdf:type` CURIEs |
| `properties` | list of properties (below) |

A property supports:

| Key | Meaning |
|---|---|
| `predicate` | CURIE (`org:identifier`) or full IRI in `<...>` |
| `path` | ElementTree path relative to the current element (default `.`); a trailing `@attr` selects an attribute value. One triple per match |
| `object` | nested resource built from each matched element, linked with `predicate` (without `predicate` it is emitted unlinked) |
| `inverse: true` | with `object`: link from the nested resource to the current subject instead |
| `paths` | list of paths whose values are collected in order (use with `join`) |
| `require` | skip the property unless this path (or any path in a list) has a non-empty value |
| `literal_template` | literal built from a template, e.g. `"{web}"` (optionally with `datatype` or `lang`) |
| `template` | build an IRI from the value, e.g. `"mailto:{value}"` |
| `value_template` | constant IRI without a path, e.g. `"{base}notice/{notice}"` |
| `as: iri` | use the value as IRI if it has a scheme, otherwise an `xsd:anyURI` literal |
| `datatype` | typed literal (e.g. `xsd:boolean`, `xsd:date`); booleans accept `true/false/1/0` only |
| `lang` | fixed language tag |
| `lang_attr` / `lang_map` | take the language from an attribute, translated through a named map (unmapped codes lower-cased) |
| `value_map` | translate values through a named map |
| `join` | combine all matches into one literal with this separator |
| `strip_spaces` | remove spaces from the value (e.g. phone numbers) |
| `context` + `properties` | evaluate nested properties against another element, on the same subject |
| `include` | insert a fragment |

Template placeholders: `{base}` (`rdf.base_iri`), `{notice}` (document name without `.xml`), `{notice_id}` and `{version}` (notice `cbc:ID[@schemeName='notice-id']` and `cbc:VersionID`), `{xpath}` (official TED path token of the current element), `{subject}` (current subject IRI), `{value}` (current value, percent-encoded), `{raw}` (unencoded), and any `vars`. Values are whitespace-normalized; empty values produce no triple.

Example: a minimal schema.org mapping:

```yaml
namespaces:
  efac: http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1
  cac: urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2
  cbc: urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2
prefixes:
  schema: https://schema.org/
root:
  select: efac:Organization
  vars: {id: efac:Company/cac:PartyIdentification/cbc:ID}
  iri: "{base}org/{notice}/{id}"
  types: [schema:Organization]
  properties:
    - {predicate: schema:name, path: efac:Company/cac:PartyName/cbc:Name, lang_attr: languageID}
    - {predicate: schema:addressCountry, path: efac:Company/cac:PostalAddress/cac:Country/cbc:IdentificationCode}
```
