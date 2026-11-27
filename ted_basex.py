#!/usr/bin/env python3
"""Ingest TED monthly packages into BaseX and query efac:Organization."""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr

import requests
import urllib3
import yaml

QUERY = """
declare namespace efac = "http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1";
declare namespace cac = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2";
declare namespace cbc = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2";
declare variable $name external;
declare variable $db external;
(: Start from the indexed cbc:Name text nodes (full-text index, case-insensitive),
   apply the exact normalized comparison, then climb to the organization.
   Path steps de-duplicate organizations with several matching names. :)
db:get($db)//cbc:Name
  [text() contains text { $name } phrase]
  [lower-case(normalize-space(.)) = lower-case(normalize-space($name))]
  /parent::cac:PartyName/parent::efac:Company/parent::efac:Organization
"""

# Same lookup, wrapped with the source document name (needed to mint RDF IRIs)
QUERY_WITH_NOTICE = QUERY.replace(
    "db:get($db)//cbc:Name", "<results>{\nfor $o in db:get($db)//cbc:Name", 1
) + """let $root := root($o)/*
return <result notice="{db:path($o)}"
               xpath="{replace(translate(path($o), '{}/[]', '  _'), 'Q .*? ', '')}"
               notice-id="{$root/cbc:ID[@schemeName = 'notice-id']}"
               version="{$root/cbc:VersionID}">{$o}</result>
}</results>
"""

# Number of notices whose root cbc:CustomizationID equals $sdk. db:text() reads the
# text index directly; the path steps keep only root-level CustomizationIDs and
# de-duplicate documents.
COUNT_SDK = """
declare namespace cbc = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2";
declare variable $db external;
declare variable $sdk external;
count(db:text($db, $sdk)/parent::cbc:CustomizationID/parent::*/parent::document-node())
"""

# Same count without the index (used to confirm a 0 from COUNT_SDK, e.g. on a
# database created before CustomizationID was indexed)
COUNT_SDK_SCAN = """
declare namespace cbc = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2";
declare variable $db external;
declare variable $sdk external;
count(db:get($db)[*/cbc:CustomizationID = $sdk])
"""

# Per-document metadata, stored as one XQuery map in the value resource META_PATH:
#   db path -> map { publication-date, ojs, notice-publication-id,      (from the notice)
#                    month, package, source, sha256, size,             (from ingest)
#                    ingested }
# Values from the notice come first, then the current ingest info (files loaded in this
# run also get a new "ingested" time), then any previously stored entry (so a rebuild or
# a nondestructive ingest keeps the details of untouched documents).
META_PATH = "meta/documents"
BUILD_META = """
declare namespace ext = "urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2";
declare namespace efext = "http://data.europa.eu/p27/eforms-ubl-extensions/1";
declare namespace efac = "http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1";
declare namespace efbc = "http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1";
declare variable $db external;
declare variable $path external;
declare variable $ingest external := "{}";
let $info := parse-json($ingest)
let $old := try { db:get-value($db, $path) } catch * { map {} }
let $now := current-dateTime()
return db:put-value($db, map:merge(
  for $d in db:get($db)
  let $p := db:path($d)
  let $pub := $d/*/ext:UBLExtensions/ext:UBLExtension/ext:ExtensionContent
                /efext:EformsExtension/efac:Publication
  let $date := string($pub/efbc:PublicationDate[1])
  let $ojs := string($pub/efbc:GazetteID[1])
  let $npid := string($pub/efbc:NoticePublicationID[1])
  return map:entry($p, map:merge((
    map:merge((
      if ($date) then map { "publication-date":
        if ($date castable as xs:date) then xs:date($date) else $date } else (),
      if ($ojs) then map { "ojs": $ojs } else (),
      if ($npid) then map { "notice-publication-id": $npid } else ()
    )),
    $info($p),
    if (map:contains($info, $p)) then map { "ingested": $now } else (),  (: loaded in this run :)
    $old($p), map { "ingested": $now }
  ), map { "duplicates": "use-first" }))
), $path)
"""

# Metadata of one document, looked up by db path or by notice publication number
SHOW_META = """
declare variable $db external;
declare variable $path external;
declare variable $key external;
let $meta := db:get-value($db, $path)
let $hits := if (map:contains($meta, $key)) then map { $key: $meta($key) }
             else map:merge(map:for-each($meta, fn($p, $m) {
               if ($m?notice-publication-id = $key) then map { $p: $m } else () }))
return serialize($hits, map { "method": "json", "indent": true(), "escape-solidus": false() })
"""

# Index status of the database (one "key: value" line per property)
INDEX_INFO = """
declare variable $db external;
let $i := db:info($db)
return string-join((
  for $e in ($i/databaseproperties/(documents, size, uptodate, timestamp),
             $i/indexes/(textindex, textinclude, ftindex, ftinclude, attrindex, tokenindex,
                         updindex, autooptimize, casesens, diacritics, stemming, maxlen))
  return name($e) || ": " || string($e)
), "&#10;")
"""

# Total number of XML documents (read from the database metadata, no scan)
TOTAL_COUNT = """
declare variable $db external;
db:info($db)/databaseproperties/documents/string()
"""

# All SDK versions with their notice counts
COUNT_SDK_ALL = """
declare namespace cbc = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2";
declare variable $db external;
for $d in db:get($db)
group by $v := string($d/*/cbc:CustomizationID)
order by $v
return $v || " " || count($d)
"""

ADMIN = """
declare variable $db external;
declare variable $input external := "";
(if (db:exists($db)) then db:drop($db) else ()),
db:create($db, if ($input = "") then () else $input, (), map {
  "textindex": true(), "attrindex": false(), "ftindex": true(),
  "textinclude": "*:Name,*:CustomizationID", "ftinclude": "*:Name",
  "updindex": false(), "autooptimize": false()
})
"""

# Create the database (same options as ADMIN) only if it does not exist yet
ENSURE_DB = """
declare variable $db external;
if (db:exists($db)) then () else db:create($db, (), (), map {
  "textindex": true(), "attrindex": false(), "ftindex": true(),
  "textinclude": "*:Name,*:CustomizationID", "ftinclude": "*:Name",
  "updindex": false(), "autooptimize": false()
})
"""

# Add or replace every *.xml of a directory visible to the BaseX server
# (db:put replaces a document stored under the same path, db:add would duplicate it)
PUT_DIR = """
declare variable $db external;
declare variable $dir external;
for $f in file:list($dir, false(), "*.xml")
return db:put($db, doc(file:resolve-path($f, $dir)), $f)
"""

# Number of *.xml files the BaseX server sees in a directory (-1 if it does not exist)
SERVER_DIR_COUNT = """
declare variable $dir external;
if (file:is-dir($dir)) then count(file:list($dir, false(), "*.xml")) else -1
"""

# Rebuild indexes once after bulk load (documents added via PUT are not indexed incrementally)
OPTIMIZE = """
declare variable $db external;
db:optimize($db, true(), map {
  "textindex": true(), "attrindex": false(), "ftindex": true(),
  "textinclude": "*:Name,*:CustomizationID", "ftinclude": "*:Name",
  "updindex": false(), "autooptimize": false()
})
"""


class BaseX:
    """Thin client for the BaseX REST API."""

    def __init__(self, cfg):
        b = cfg["basex"]
        self.rest = b["url"].rstrip("/") + "/rest"
        self.db = b["database"]
        self.s = requests.Session()
        self.s.auth = (b["username"], b["password"])
        self.s.verify = bool(b.get("verify_tls", True))
        if not self.s.verify:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def query(self, xquery, variables, url=None):
        vars_xml = "".join(
            f"<variable name={quoteattr(k)} value={quoteattr(v)}/>"
            for k, v in variables.items()
        )
        body = f"<query xmlns=\"http://basex.org/rest\"><text>{escape(xquery)}</text>{vars_xml}</query>"
        r = self.s.post(url or self.rest, data=body.encode("utf-8"),
                        headers={"Content-Type": "application/xml"})
        if not r.ok:
            raise RuntimeError(f"BaseX error {r.status_code}: {r.text}")
        return r.text

    def recreate_db(self, server_input=""):
        """Drop/create the database; if server_input is a path visible to the
        BaseX server, all XML files below it are bulk-loaded and indexed."""
        self.query(ADMIN, {"db": self.db, "input": server_input})

    def ensure_db(self):
        """Create the database if it does not exist; returns True if it was created."""
        existed = self.query("declare variable $db external; db:exists($db)",
                             {"db": self.db}).strip() == "true"
        if not existed:
            self.query(ENSURE_DB, {"db": self.db})
        return not existed

    def server_file_exists(self, path):
        return self.query("declare variable $p external; file:exists($p)",
                          {"p": path}).strip() == "true"

    def verify_shared_dir(self, server_dir, local_dir, expected):
        """Fail before touching the database if the server does not see the files."""
        n = int(self.query(SERVER_DIR_COUNT, {"dir": server_dir}).strip())
        if n != expected:
            seen = "does not exist" if n < 0 else f"contains {n} .xml files"
            raise RuntimeError(
                f"BaseX cannot see the extracted files: on the server {server_dir} {seen}, "
                f"locally {local_dir} contains {expected}.\n"
                f"  Mount {local_dir.parent} at {server_dir.rsplit('/', 1)[0]} in the BaseX "
                f"container, or remove basex.server_temp_dir to load over HTTP.\n"
                f"  The database '{self.db}' was not modified. Run 'make check' to test the shared folder.")

    def put_dir(self, server_dir):
        self.query(PUT_DIR, {"db": self.db, "dir": server_dir.rstrip("/") + "/"})

    def count_docs(self):
        return int(self.query(TOTAL_COUNT, {"db": self.db}).strip() or 0)

    def optimize_db(self):
        self.query(OPTIMIZE, {"db": self.db})

    def build_meta(self, ingest_info=None):
        """(Re)build the per-document metadata map (see BUILD_META)."""
        self.query(BUILD_META, {"db": self.db, "path": META_PATH,
                                "ingest": json.dumps(ingest_info or {})})

    def add(self, name, data):
        r = self.s.put(f"{self.rest}/{quote(self.db)}/{quote(name)}", data=data,
                       headers={"Content-Type": "application/xml"})
        if not r.ok:
            raise RuntimeError(f"Cannot add {name}: {r.status_code} {r.text}")


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def download(url, dest):
    with requests.get(url, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


def extract_xml(archive, out_dir, record=None):
    """Extract every .xml at any depth (including nested archives) flat into out_dir.
    If record is a dict, it receives {stored file name: path inside the package}
    (nested archives are joined with '!', e.g. 'a.zip!dir/notice.xml')."""
    count = 0
    chain = []

    def save(name, fileobj):
        nonlocal count
        base = Path(name).name
        target = out_dir / base
        i = 1
        while target.exists():  # avoid name collisions between directories
            target = out_dir / f"{Path(base).stem}_{i}{Path(base).suffix}"
            i += 1
        with open(target, "wb") as f:
            shutil.copyfileobj(fileobj, f)
        if record is not None:
            record[target.name] = "!".join(chain + [name])
        count += 1

    def walk(opener, kind):
        with opener as a:
            if kind == "zip":
                members = [(m.filename, lambda m=m: a.open(m)) for m in a.infolist() if not m.is_dir()]
            else:
                members = [(m.name, lambda m=m: a.extractfile(m)) for m in a.getmembers() if m.isfile()]
            for name, get in members:
                low = name.lower()
                if low.endswith(".xml"):
                    f = get()
                    save(name, f)
                    f.close()
                elif low.endswith((".zip", ".tar", ".tar.gz", ".tgz")):
                    nested = out_dir / f".nested_{count}_{Path(name).name}"
                    with get() as src, open(nested, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    chain.append(name)
                    walk_path(nested)
                    chain.pop()
                    nested.unlink()

    def walk_path(p):
        if zipfile.is_zipfile(p):
            walk(zipfile.ZipFile(p), "zip")
        elif tarfile.is_tarfile(p):
            walk(tarfile.open(p), "tar")
        else:
            raise RuntimeError(f"Unsupported archive format: {p}")

    walk_path(archive)
    return count


def clear_dir(d):
    """Empty a directory but keep it (it may be a bind-mount point)."""
    if d.exists():
        for c in d.iterdir():
            shutil.rmtree(c) if c.is_dir() and not c.is_symlink() else c.unlink()


def cmd_ingest(cfg, months, recreate=True):
    """Download, extract and load monthly packages.
    recreate=True:  drop and recreate the database (ingest).
    recreate=False: keep the database and its documents; add new notices and replace
                    notices stored under the same name (nondestructive-ingest)."""
    tmp = Path(cfg["temp_dir"]).expanduser().resolve()
    bx = BaseX(cfg)
    server_tmp = cfg["basex"].get("server_temp_dir")  # temp_dir as seen by BaseX
    try:
        clear_dir(tmp)
        xml_dir = tmp / "xml"
        xml_dir.mkdir(parents=True, exist_ok=True)
        info = {}  # stored file name -> ingest metadata
        for month in months:
            url = cfg["ted"]["package_url"].format(month=month)
            pkg = tmp / f"{month}.pkg"
            print(f"Downloading {url}", file=sys.stderr)
            download(url, pkg)
            sources = {}
            n = extract_xml(pkg, xml_dir, sources)
            pkg.unlink()
            for fname, src in sources.items():
                info[fname] = {"month": month, "package": url, "source": src}
            print(f"  extracted {n} XML files", file=sys.stderr)
        files = sorted(xml_dir.glob("*.xml"))
        if server_tmp:  # make sure the server sees the same files before changing the database
            bx.verify_shared_dir(server_tmp.rstrip("/") + "/xml", xml_dir, len(files))
        for f in files:
            data = f.read_bytes()
            info.setdefault(f.name, {}).update(
                {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
        if not recreate:
            if bx.ensure_db():
                print(f"Created database '{bx.db}'", file=sys.stderr)
            before = bx.count_docs()
            print(f"Adding to database '{bx.db}' ({before} documents)", file=sys.stderr)
            if server_tmp:
                bx.put_dir(server_tmp.rstrip("/") + "/xml")
            else:
                for i, f in enumerate(files, 1):
                    bx.add(f.name, f.read_bytes())   # REST PUT replaces an existing path
                    if i % 500 == 0:
                        print(f"  ingested {i}/{len(files)}", file=sys.stderr)
            print("Rebuilding indexes (OPTIMIZE ALL)", file=sys.stderr)
            bx.optimize_db()
            print("Updating document metadata", file=sys.stderr)
            bx.build_meta(info)
            after = bx.count_docs()
            added = after - before
            print(f"Loaded {len(files)} files into '{bx.db}': {added} added, "
                  f"{len(files) - added} replaced; {after} documents in total", file=sys.stderr)
            return
        print(f"Recreating database '{bx.db}'", file=sys.stderr)
        if server_tmp:
            # Bulk load straight from the shared folder; indexes built on create.
            bx.recreate_db(server_tmp.rstrip("/") + "/xml")
        else:
            bx.recreate_db()
            for i, f in enumerate(files, 1):
                bx.add(f.name, f.read_bytes())
                if i % 500 == 0:
                    print(f"  ingested {i}/{len(files)}", file=sys.stderr)
            print("Building indexes (OPTIMIZE ALL)", file=sys.stderr)
            bx.optimize_db()
        print("Storing document metadata", file=sys.stderr)
        bx.build_meta(info)
        print(f"Ingested {len(files)} files into '{bx.db}'", file=sys.stderr)
    finally:
        clear_dir(tmp)


def cmd_query(cfg, name, output, fmt="xml"):
    bx = BaseX(cfg)
    if fmt == "ttl":
        from ted_rdf import MappingEngine
        rdf_cfg = cfg.get("rdf", {})
        engine = MappingEngine.from_file(rdf_cfg.get("mapping", "mapping.yaml"),
                                         rdf_cfg.get("base_iri", "http://example.org/ted/"))
        xml = bx.query(QUERY_WITH_NOTICE, {"name": name, "db": bx.db})
        result = engine.add_results(xml).turtle()
    else:
        result = bx.query(QUERY, {"name": name, "db": bx.db})
    print(result)
    if output:
        Path(output).write_text(result, encoding="utf-8")
        print(f"Written to {output}", file=sys.stderr)


CHECK_QUERY = """
declare variable $db external;
string-join((
  "version: " || db:system()//version,
  "user: " || user:current(),
  "database exists: " || db:exists($db),
  if (db:exists($db)) then (
    let $i := db:info($db)
    return ("documents: " || $i/databaseproperties/documents,
            "size: " || $i/databaseproperties/size,
            "indexes up to date: " || $i/databaseproperties/uptodate,
            "metadata entries: " || (try { map:size(db:get-value($db, "meta/documents")) }
                                     catch * { 0 }))
  ) else ()
), "&#10;")
"""


def cmd_check(cfg, timeout=10):
    """Test connectivity step by step: server reachable, credentials, database.
    Returns a process exit code (0 = OK)."""
    b = cfg["basex"]
    bx = BaseX(cfg)
    print(f"Server:   {bx.rest}")
    print(f"User:     {b['username']}  (TLS verification {'on' if bx.s.verify else 'off'})")
    print(f"Database: {bx.db}")
    # 1) reachability, without credentials
    try:
        r = requests.get(bx.rest, timeout=timeout, verify=bx.s.verify)
    except requests.exceptions.SSLError as e:
        print(f"FAIL  TLS error: {e}")
        msg = str(e).lower()
        plain = bx.rest.replace("https://", "http://", 1)
        if not bx.s.verify or "record layer" in msg or "wrong version number" in msg:
            # The TLS handshake itself failed: usually HTTPS sent to a plain-HTTP port
            # (e.g. BaseX's default 8080), not an untrusted certificate.
            hint = ""
            if bx.rest.startswith("https://"):
                try:
                    if requests.get(plain, timeout=timeout).status_code in (200, 401):
                        hint = f" (verified: {plain} answers)"
                except requests.RequestException:
                    pass
            print(f"      the port does not speak HTTPS; use http:// in basex.url{hint}")
        else:
            print("      certificate not trusted; set basex.verify_tls: false for self-signed certificates")
        return 2
    except requests.exceptions.ConnectionError as e:
        print(f"FAIL  server not reachable: {e}\n      check basex.url and that BaseX is running")
        return 2
    except requests.exceptions.Timeout:
        print(f"FAIL  no answer within {timeout} s")
        return 2
    if r.status_code not in (200, 401):
        print(f"FAIL  unexpected HTTP {r.status_code} from {bx.rest}; is this the BaseX REST API?")
        return 2
    print("OK    server reachable")
    # 2) credentials
    try:
        info = bx.s.post(bx.rest, timeout=timeout, headers={"Content-Type": "application/xml"},
                         data=('<query xmlns="http://basex.org/rest"><text>'
                               + escape(CHECK_QUERY) + f'</text><variable name="db" value={quoteattr(bx.db)}/>'
                               + '</query>').encode("utf-8"))
    except requests.RequestException as e:
        print(f"FAIL  request failed: {e}")
        return 2
    if info.status_code == 401:
        print("FAIL  authentication rejected; check basex.username / basex.password")
        return 3
    if not info.ok:
        print(f"FAIL  query failed (HTTP {info.status_code}): {info.text.strip()}")
        return 3
    print("OK    authenticated")
    # 3) database
    for line in info.text.strip().splitlines():
        print(f"      {line}")
    rc = 0
    server_tmp = b.get("server_temp_dir")
    if server_tmp:
        # 4) shared folder: a probe file written locally must be visible to the server
        local = Path(cfg["temp_dir"]).expanduser().resolve()
        probe = f".basex-check-{os.getpid()}"
        try:
            local.mkdir(parents=True, exist_ok=True)
            (local / probe).write_text("probe")
            seen = bx.server_file_exists(server_tmp.rstrip("/") + "/" + probe)
        except (OSError, RuntimeError, requests.RequestException) as e:
            seen, err = False, e
        else:
            err = None
        finally:
            (local / probe).unlink(missing_ok=True)
        if seen:
            print(f"OK    shared folder: {local} is visible to BaseX as {server_tmp}")
        else:
            print(f"FAIL  shared folder: BaseX does not see {local} at {server_tmp}"
                  + (f" ({err})" if err else ""))
            print(f"      mount {local} at {server_tmp} in the BaseX container, "
                  "or remove basex.server_temp_dir to load over HTTP")
            rc = 4
    if "database exists: false" in info.text:
        print("WARN  database does not exist yet; run make ingest or make nondestructive-ingest")
    elif "indexes up to date: false" in info.text:
        print("WARN  indexes are not up to date; run make optimize")
    else:
        print("OK    database ready")
    return rc


def cmd_count_sdk(cfg, sdk):
    bx = BaseX(cfg)
    if sdk:
        count = bx.query(COUNT_SDK, {"db": bx.db, "sdk": sdk}).strip()
        if count == "0":  # the index may not cover CustomizationID: confirm with a scan
            count = bx.query(COUNT_SDK_SCAN, {"db": bx.db, "sdk": sdk}).strip()
        print(count)
    else:
        print(bx.query(COUNT_SDK_ALL, {"db": bx.db}).strip())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("-c", "--config", default="config.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest", help="download monthly packages and load into BaseX")
    i.add_argument("months", nargs="+", help="e.g. 2024-1 2024-2")
    n = sub.add_parser("nondestructive-ingest",
                       help="add packages to the existing database (created if missing); "
                            "notices with the same name are replaced")
    n.add_argument("months", nargs="+", help="e.g. 2024-1 2024-2")
    q = sub.add_parser("query", help="find efac:Organization by company name")
    q.add_argument("name")
    q.add_argument("-o", "--output", help="also write result to this file")
    q.add_argument("-f", "--format", choices=["xml", "ttl"], default="xml",
                   help="raw XML (default) or RDF Turtle")
    c = sub.add_parser("count-sdk", help="count notices per eForms SDK version (cbc:CustomizationID)")
    c.add_argument("sdk", nargs="?", help="exact value, e.g. eforms-sdk-1.13; omit to list all versions")
    sub.add_parser("check", help="test connectivity: server, credentials, database status")
    sub.add_parser("total-count", help="total number of XML documents in the database")
    sub.add_parser("metadata", help="(re)build per-document metadata from the stored notices")
    sm = sub.add_parser("show-meta", help="show metadata of a document")
    sm.add_argument("key", help="db path (e.g. 00070581_2026.xml) or notice publication number (e.g. 00070581-2026)")
    sub.add_parser("index-info", help="show index status and options of the database")
    sub.add_parser("optimize", help="rebuild the indexes of the existing database")
    a = p.parse_args()
    cfg = load_config(a.config)
    try:
        if a.cmd == "check":
            sys.exit(cmd_check(cfg))
        if a.cmd == "ingest":
            cmd_ingest(cfg, a.months)
        elif a.cmd == "nondestructive-ingest":
            cmd_ingest(cfg, a.months, recreate=False)
        elif a.cmd == "metadata":
            bx = BaseX(cfg)
            print(f"Building metadata of '{bx.db}'", file=sys.stderr)
            bx.build_meta()
        elif a.cmd == "show-meta":
            bx = BaseX(cfg)
            print(bx.query(SHOW_META, {"db": bx.db, "path": META_PATH, "key": a.key}).strip())
        elif a.cmd == "index-info":
            bx = BaseX(cfg)
            print(bx.query(INDEX_INFO, {"db": bx.db}).strip())
        elif a.cmd == "optimize":
            bx = BaseX(cfg)
            print(f"Rebuilding indexes of '{bx.db}'", file=sys.stderr)
            bx.optimize_db()
        elif a.cmd == "total-count":
            bx = BaseX(cfg)
            print(bx.query(TOTAL_COUNT, {"db": bx.db}).strip())
        elif a.cmd == "count-sdk":
            cmd_count_sdk(cfg, a.sdk)
        else:
            cmd_query(cfg, a.name, a.output, a.format)
    except (RuntimeError, requests.RequestException) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
