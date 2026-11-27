"""Convert XML query results to RDF (Turtle) using a declarative YAML mapping.

The mapping file (default: mapping.yaml) defines namespaces, RDF prefixes, the root
resource and its properties. See README "Configurable RDF mapping" for the syntax.

Input XML: <results><result notice="...">ELEMENT</result>...</results>
"""
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote

import yaml
from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import RDF, XSD

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_IRI_SAFE = "-_.~@+"


class MappingError(RuntimeError):
    pass


def _norm(s):
    return " ".join((s or "").split())


class MappingEngine:
    def __init__(self, mapping, base_iri):
        self.base = base_iri if base_iri.endswith(("/", "#")) else base_iri + "/"
        self.ns = mapping.get("namespaces", {})
        self.maps = mapping.get("maps", {})
        self.fragments = mapping.get("fragments", {})
        if "root" not in mapping:
            raise MappingError("mapping has no 'root' section")
        self.root = mapping["root"]
        self.prefixes = {p: self._fill(uri, {"base": self.base}, encode=False)
                         for p, uri in mapping.get("prefixes", {}).items()}
        for p, uri in (("rdf", str(RDF)), ("rdfs", "http://www.w3.org/2000/01/rdf-schema#"),
                       ("xsd", str(XSD))):
            self.prefixes.setdefault(p, uri)
        self.g = Graph()
        for p, uri in self.prefixes.items():
            self.g.bind(p, uri)

    @classmethod
    def from_file(cls, path, base_iri):
        with open(path, encoding="utf-8") as f:
            return cls(yaml.safe_load(f), base_iri)

    # ---------- helpers ----------
    def curie(self, term):
        """Expand 'prefix:local' or '<full-iri>' to a URIRef."""
        if term.startswith("<") and term.endswith(">"):
            return URIRef(term[1:-1])
        prefix, sep, local = term.partition(":")
        if not sep or prefix not in self.prefixes:
            raise MappingError(f"unknown prefix in term '{term}'")
        return URIRef(self.prefixes[prefix] + local)

    @staticmethod
    def _fill(template, env, encode=True):
        """Substitute {placeholders}; returns None if any is missing."""
        missing = False

        def sub(m):
            nonlocal missing
            key = m.group(1)
            if key == "raw":
                v = env.get("value")
                if v is None:
                    missing = True
                    return ""
                return str(v)
            v = env.get(key)
            if v is None:
                missing = True
                return ""
            v = str(v)
            return quote(v, safe=_IRI_SAFE) if encode and key not in ("base", "subject", "xpath") else v

        out = _PLACEHOLDER.sub(sub, template)
        return None if missing else out

    def _select(self, el, path):
        """Elements matched by an ElementTree path; '.' is the element itself."""
        if not path or path == ".":
            return [el]
        return el.findall(path, self.ns)

    def _values(self, el, path):
        """String values for a path; supports a trailing '/@attr' or '@attr'."""
        path = path or "."
        if "@" in path:
            elem_path, _, attr = path.rpartition("@")
            elem_path = elem_path.rstrip("/") or "."
            attr = self._qname(attr)
            return [_norm(e.get(attr)) for e in self._select(el, elem_path) if e.get(attr)]
        return [_norm("".join(e.itertext())) for e in self._select(el, path)]

    def _qname(self, name):
        prefix, sep, local = name.partition(":")
        return f"{{{self.ns[prefix]}}}{local}" if sep and prefix in self.ns else name

    def _required(self, el, require):
        """True if no requirement, or any of the given paths has a non-empty value."""
        if not require:
            return True
        paths = [require] if isinstance(require, str) else require
        return any(v for path in paths for v in self._values(el, path))

    def _expand(self, props):
        for p in props or []:
            if "include" in p:
                if p["include"] not in self.fragments:
                    raise MappingError(f"unknown fragment '{p['include']}'")
                yield from self._expand(self.fragments[p["include"]])
            else:
                yield p

    # ---------- mapping ----------
    def add_results(self, xml_text):
        root = ET.fromstring(xml_text)
        for res in root.findall("result"):
            # every <result> attribute is a template variable ('-' becomes '_')
            env = {k.replace("-", "_"): (_norm(v) or None) for k, v in res.attrib.items()}
            env["notice"] = (env.get("notice") or "unknown").removesuffix(".xml")
            env["base"] = self.base
            self._parents = {c: p for p in res.iter() for c in p}
            self._anchor = {}
            for el in self._select(res, self.root["select"]):
                if env.get("xpath"):          # XPath token of the root element in its document
                    self._anchor[el] = env["xpath"]
                self._resource(self.root, el, env)
        return self

    def _xpath(self, el):
        """Official TED-style path token, e.g. _ContractAwardNotice1_..._Company1_PostalAddress1,
        extended from the root element's token by local name + same-name sibling position."""
        if el in self._anchor:
            return self._anchor[el]
        parent = self._parents.get(el)
        if parent is None or not self._anchor:
            return None
        base = self._xpath(parent)
        if base is None:
            return None
        pos = [c for c in parent if c.tag == el.tag].index(el) + 1
        return f"{base}_{el.tag.rpartition('}')[2]}{pos}"

    def _resource(self, spec, el, env):
        if not self._required(el, spec.get("require")):
            return None
        env = dict(env)
        env["value"] = _norm("".join(el.itertext())) or None  # text of the matched element
        env["xpath"] = self._xpath(el)                          # path token of the matched element
        for name, path in (spec.get("vars") or {}).items():
            vals = [v for v in self._values(el, path) if v]
            env[name] = vals[0] if vals else None
        iri = self._fill(spec["iri"], env) if spec.get("iri") else None
        s = URIRef(iri) if iri else BNode()
        env["subject"] = str(s) if iri else None
        for t in spec.get("types", []):
            self.g.add((s, RDF.type, self.curie(t)))
        self._properties(s, spec.get("properties"), el, env)
        return s

    def _properties(self, s, props, el, env):
        for p in self._expand(props):
            if "context" in p:
                for ctx in self._select(el, p["context"]):
                    self._properties(s, p.get("properties"), ctx, env)
                continue
            if not self._required(el, p.get("require")):
                continue
            if "object" in p:
                # without a predicate the nested resource is emitted but not linked
                pred = self.curie(p["predicate"]) if p.get("predicate") else None
                for child in self._select(el, p.get("path", ".")):
                    o = self._resource(p["object"], child, env)
                    if o is not None and pred is not None:
                        # inverse: the nested resource points to the current subject
                        self.g.add((o, pred, s) if p.get("inverse") else (s, pred, o))
                continue
            pred = self.curie(p["predicate"])
            if "value_template" in p:
                v = self._fill(p["value_template"], env, encode=False)
                if v:
                    self.g.add((s, pred, URIRef(v)))
                continue
            if "literal_template" in p:
                v = self._fill(p["literal_template"], env, encode=False)
                if v:
                    dt = self.curie(p["datatype"]) if p.get("datatype") else None
                    self.g.add((s, pred, Literal(v, datatype=dt, lang=p.get("lang"))))
                continue
            if "paths" in p:   # values from several paths, in order (use with join)
                elems = None
                values = [v for path in p["paths"] for v in self._values(el, path)]
            else:
                path = p.get("path", ".")
                elems = self._select(el, path) if "@" not in path else None
                values = self._values(el, path)
            if p.get("join") is not None:
                joined = p["join"].join(v for v in values if v)
                values, elems = ([joined] if joined else []), None
            for i, v in enumerate(values):
                if not v:
                    continue
                obj = self._object(p, v, env, elems[i] if elems else None)
                if obj is not None:
                    self.g.add((s, pred, obj))

    def _object(self, p, v, env, elem):
        if p.get("value_map"):
            v = self.maps[p["value_map"]].get(v, v)
        if p.get("strip_spaces"):
            v = v.replace(" ", "")
        if p.get("template"):
            iri = self._fill(p["template"], {**env, "value": v})
            return URIRef(iri) if iri else None
        if p.get("as") == "iri":
            return URIRef(v.replace(" ", "%20")) if _SCHEME.match(v) else Literal(v, datatype=XSD.anyURI)
        if p.get("datatype"):
            dt = self.curie(p["datatype"])
            if dt == XSD.boolean:
                b = {"true": "true", "1": "true", "false": "false", "0": "false"}.get(v.lower())
                return Literal(b, datatype=dt) if b else None
            return Literal(v, datatype=dt)
        lang = p.get("lang")
        if p.get("lang_attr") and elem is not None:
            code = elem.get(self._qname(p["lang_attr"]))
            if code:
                lang = self.maps.get(p.get("lang_map"), {}).get(code, code.lower())
        return Literal(v, lang=lang) if lang else Literal(v)

    def turtle(self):
        return self.g.serialize(format="turtle")
