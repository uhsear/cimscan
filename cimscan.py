#!/usr/bin/env python
"""Report every data source in a tree of .aprx, .lyrx, .mapx and .pagx files with no ArcGIS licence.

Point it at a folder of ArcGIS Pro documents and it prints, for every layer and
standalone table, the workspace it reads from, the dataset it asks for, and
whether that path is on disk right now. A document it cannot parse is reported
UNSUPPORTED and counted, never folded into the clean pile. That second half
matters more than the first: a scanner that returns zero sources for a file it
could not open tells you the project is fine when it has no idea.

The obvious tool is arcpy. `arcpy.mp.ArcGISProject(path).listBrokenDataSources()`
does this properly, understands every layer type Pro understands, and is written
by the people who own the format. It also needs a licensed Pro seat and a
checked-out licence on the machine that runs it, which is never the file server
the projects actually live on. That is the gap. This reads the CIM bytes
directly, so it runs on the server, in a scheduled task, or in CI, on a bare
python3. It knows less than arcpy does. It runs where arcpy cannot.

    python cimscan.py --self-test
    python cimscan.py \\\\fileserver\\projects
    python cimscan.py \\\\fileserver\\projects --filter sde:sqlserver:dbhost1
    python cimscan.py \\\\fileserver\\projects --json > sources.json
    python cimscan.py --diff before.lyrx after.lyrx

Exit codes: 0 every document parsed, every folder listed and every shown source
checked, 1 at least one UNSUPPORTED document or unlistable folder, 2 the scan
path does not exist, 3 a shown source is unknown, or with --strict MISSING too
(1 wins when both hold), 64 usage error.
"""

from __future__ import print_function

import argparse
import json
import ntpath
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

# =============================================================================
# CONFIGURATION. Deliberately not flags. Change here, not at the call site.
# =============================================================================

# Document extensions walked when the target is a directory.
DOCUMENT_EXTENSIONS = (".aprx", ".lyrx", ".mapx", ".pagx")

# Packages that can hold any number of those documents. The walk reports each
# one as UNSUPPORTED, because a folder of packages is not an empty folder.
PACKAGE_EXTENSIONS = (".mpkx", ".ppkx", ".lpkx", ".sd")

# Entries inside a zipped document that are worth parsing as CIM.
CIM_PART_EXTENSIONS = (".xml", ".json")

# Extensions that name a real ArcGIS file this tool does not read. The value is
# the whole note, so the user learns the file type and where to go next. An
# .sde is a database connection file (Esri: "a file that ArcGIS uses to connect
# to a database"), not a CIM document, and stalehost is the tool that handles it.
NOT_CIM = {
    ".sde": "an .sde is an ArcGIS database connection file, not a CIM "
            "document, so cimscan does not open it. To find a stale host in "
            ".sde files, use stalehost: https://github.com/uhsear/stalehost",
}
NOT_CIM.update((ext, "a package (%s) was not opened, so the data sources in it "
                     "are not in this report. Extract it, then scan the "
                     "extracted folder" % ext) for ext in PACKAGE_EXTENSIONS)

# What a redacted secret is replaced with. This is what lands in the text
# report, in --json and in --diff.
REDACTION = "***REDACTED***"

# A connection-string key holding one of these substrings carries a secret. An
# .sde property set uses PASSWORD and ENCRYPTED_PASSWORD, so the match is on a
# substring rather than on a list of names Esri is free to add to. PASS covers
# PASSWORD, PASSWD and PASSPHRASE, and KEY covers every API, account and access
# key spelling. SIG is a signed-URL signature (sig=, SIGNATURE). TOKEN, SECRET,
# SESSION, AUTH (auth=, AUTHORIZATION), BEARER, COOKIE and CRED (CREDENTIAL,
# creds=) are here because a portal or feature service connection stores its
# credential under one of those names, and a
# token in a ticket is as usable as a password until it expires. The match errs
# toward hiding: a harmless key such as KEYFILE loses its value too. The one
# exception is the word AUTHENTICATION: AUTHENTICATION_MODE=DBMS is an .sde
# property that names how to sign in and holds no secret.
SECRET_KEY_MARKERS = ("PASS", "PW", "TOKEN", "SECRET", "KEY", "CRED",
                      "SIG", "SESSION", "AUTH", "BEARER", "COOKIE")

# The part name given to a document that holds its layer at the root instead of
# in a definitions array. Any name that no CIMPATH can spell would do; this one
# is readable when it reaches a report.
DOCUMENT_ROOT = "(document)"

# Depth cap on layer nesting. Parts already referenced are tracked and skipped,
# but an inline child object has no part name to track, so the cap stays.
MAX_NESTING_DEPTH = 64

# =============================================================================
# End of CONFIGURATION.
# =============================================================================

XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"

# Document status.
OK = "OK"
UNSUPPORTED = "UNSUPPORTED"

# Presence verdicts. UNKNOWN means not checked, which is not the same as absent.
PRESENT = "present"
MISSING = "MISSING"
UNKNOWN = "unknown"


class Source(object):
    """One data source, already redacted, with no file handle left open."""

    def __init__(self, document, container, layer, kind, dataset, dataset_type,
                 workspace, path, present, split=(), split_unchecked=False):
        self.document = document
        self.container = container
        self.layer = layer
        self.kind = kind
        self.dataset = dataset
        self.dataset_type = dataset_type
        self.workspace = workspace          # redacted at construction
        self.path = path                    # resolved, or None when not a path
        self.present = present              # True, False, or None = not checked
        self.split = list(split)            # why its names disagree, or empty
        self.split_unchecked = split_unchecked   # names could not be compared

    @property
    def state(self):
        if self.present is None:
            return UNKNOWN
        return PRESENT if self.present else MISSING

    def to_dict(self):
        return {
            "document": self.document,
            "container": self.container,
            "layer": self.layer,
            "connection": self.kind,
            "dataset": self.dataset,
            "datasetType": self.dataset_type,
            "workspace": self.workspace,
            "path": self.path,
            "state": self.state,
            "split": self.split,
            "splitUnchecked": self.split_unchecked,
        }

    def __repr__(self):
        return "Source(%s/%s -> %s)" % (self.container, self.layer, self.dataset)


class Document(object):
    """The result for one file on disk, including why it could not be read."""

    def __init__(self, path, status, sources, notes, contents=()):
        self.path = path
        self.status = status
        self.sources = sources
        self.notes = notes
        self.contents = contents

    def to_dict(self):
        return {
            "document": self.path,
            "status": self.status,
            "notes": self.notes,
            "sources": [s.to_dict() for s in self.sources],
        }

    def __repr__(self):
        return "Document(%s, %s, %d source(s))" % (
            self.path, self.status, len(self.sources))


# ----------------------------------------------------------------- pure core
# Everything down to the "documents on disk" divider takes strings or bytes and
# returns data. No file is opened here, which is what lets the self-test cover
# the parser, the redaction and the grouping with nothing installed.

def _local(tag):
    """An element tag without the namespace, if a namespace survived the parse."""
    return tag.rsplit("}", 1)[-1]


def _from_xml(element):
    """Normalise a CIM XML element into the shape CIM JSON already has.

    CIM ships two serialisations of one object model. An .aprx holds XML parts
    (older files) or JSON parts (Pro 3.6), a .lyrx holds JSON, and the member names differ only in case:
    <DataConnection> in XML is "dataConnection" in JSON. Lower-casing every key
    here collapses that difference, so one extractor reads both instead of two
    that drift apart.
    """
    cim_type = (element.get(XSI_TYPE) or "").rsplit(":", 1)[-1]

    # ArrayOfString, ArrayOfCIMView and the rest are plain lists on the JSON
    # side. Tested before the leaf test so an empty array becomes [], not "".
    if cim_type.startswith("ArrayOf"):
        return [_from_xml(child) for child in element]

    if len(element) == 0:
        return element.text or ""

    node = {}
    for child in element:
        key = _local(child.tag).lower()
        value = _from_xml(child)
        if key in node:
            # Repeated sibling tags with no ArrayOf wrapper still mean a list.
            if not isinstance(node[key], list):
                node[key] = [node[key]]
            node[key].append(value)
        else:
            node[key] = value
    if cim_type:
        node["type"] = cim_type
    return node


def _lower_keys(obj):
    """Lower-case every key of decoded CIM JSON. Values are left alone."""
    if isinstance(obj, dict):
        return dict((k.lower(), _lower_keys(v)) for k, v in obj.items())
    if isinstance(obj, list):
        return [_lower_keys(v) for v in obj]
    return obj


def parse_cim(data):
    """Parse one CIM part, XML or JSON, into the normalised dict shape.

    Dispatch is on the first byte, not on the file extension. A part inside an
    .aprx is JSON (Pro 3.6) or XML (older), a .lyrx or .mapx on disk is JSON,
    and none announces which.
    """
    raw = data.encode("utf-8") if isinstance(data, str) else data
    raw = raw.lstrip(b"\xef\xbb\xbf").lstrip()
    if not raw:
        raise ValueError("empty CIM part")
    if raw[:1] == b"{":
        return _lower_keys(json.loads(raw.decode("utf-8")))
    return _from_xml(ET.fromstring(raw))


def parse_properties(text):
    """Split an Esri connection string into its KEY=VALUE properties."""
    props = {}
    for chunk in (text or "").split(";"):
        key, sep, value = chunk.partition("=")
        if sep:
            props[key.strip().upper()] = value.strip()
    return props


# A secret-bearing NAME=value pair anywhere inside a chunk: after "?", after
# "&", after another "=" (CUSTOMPARAMETERS=token=...) or at the start. The
# value stops at the next separator.
_SECRET_PAIR = re.compile(
    r"([^\s=&;?#]*(?:%s)[^\s=&;?#]*)=([^&;?#]*)"
    % "|".join(re.escape(m) for m in SECRET_KEY_MARKERS), re.IGNORECASE)

# scheme://user:password@host, the one credential spelling with no "=" in it.
# The password runs to the LAST "@" before the path, so one holding "@" goes whole.
_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^/:@\s;?#]*):[^/\s;?#]*@")

# Non-secret property names an Esri connection string carries. After a secret
# property, a chunk with "=" is the rest of the password unless its key is on
# this list, so an unlisted key is over-redacted, not printed.
_CONNECTION_KEYS = frozenset((
    "SERVER", "INSTANCE", "DATABASE", "USER", "AUTHENTICATION_MODE",
    "DBCLIENT", "DB_CONNECTION_PROPERTIES", "PROJECT_INSTANCE", "VERSION",
    "BRANCH", "HISTORICAL_NAME", "HISTORICAL_TIMESTAMP", "URL", "PORTAL",
    "CUSTOMPARAMETERS", "PROXYURL", "CONNECTION_PROPERTIES"))

# A property name, as opposed to the front of a URL that holds a "?token=" key.
_PLAIN_KEY = re.compile(r"^[\w .-]*$")

# Any URL scheme. At least two characters, so a drive letter is not one.
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+://")


def _split_properties(text):
    """Split a connection string on ";", except inside a quoted value.

    A quote opens only straight after "=", so an apostrophe in a path does not
    swallow the rest of the string. An unclosed quote runs to the end, which
    over-redacts.
    """
    chunks, current, quote = [], [], None
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'" and index and text[index - 1] == "=":
            quote = char
        elif char == ";":
            chunks.append("".join(current))
            current = []
            continue
        current.append(char)
    chunks.append("".join(current))
    return chunks


def _secret_name(key):
    """True when a key name holds a secret marker."""
    return any(m in key.upper().replace("AUTHENTICATION", "")
               for m in SECRET_KEY_MARKERS)


# Names read from a scanned file reach a terminal in the text report. Control,
# bidi and zero-width characters in them can rewrite or forge report lines.
_UNPRINTABLE = re.compile(u"[\x00-\x1f\x7f-\x9f\u200b-\u200d\u202a-\u202e"
                          u"\u2066-\u2069\ufeff]")


def printable(text):
    """Text for a terminal: each control, bidi or zero-width character is a ?."""
    return _UNPRINTABLE.sub("?", "%s" % (text,))


def redact(text):
    """Replace every secret-bearing value in a connection string.

    An .sde connection saved with a stored credential carries PASSWORD=... or
    ENCRYPTED_PASSWORD=... in clear text inside the document. Scanning a shared
    drive and printing what you found is how that credential reaches a ticket, a
    chat log and a CI artefact. Redaction happens where the Source is built, so
    one call covers every output mode instead of each formatter remembering.

    The string is split into properties on ";" outside quotes. A property whose
    key holds a secret marker loses its whole value, "&" and "?" included, since
    a password may contain either. A chunk with no "=" straight after such a
    property is the rest of a password that held a ";", so it goes too, and so
    does a chunk with "=" whose key is no known connection property
    (PASSWORD=ab;cd=ef). Every other property is searched for NAME=value pairs with a secret name, which
    finds a token in a service URL query string and one inside
    CUSTOMPARAMETERS=token=..., and for scheme://user:password@host. A string
    with nothing to redact comes out unchanged.
    """
    if not text:
        return ""
    out = []
    swallowing = False
    for chunk in _split_properties(text):
        key, sep, _value = chunk.partition("=")
        if sep and _PLAIN_KEY.match(key) and _secret_name(key):
            out.append("%s=%s" % (key, REDACTION))
            swallowing = True
        elif swallowing and chunk.strip() and (
                not sep or key.strip().upper() not in _CONNECTION_KEYS):
            continue
        else:
            swallowing = False
            chunk = _USERINFO.sub(lambda m: m.group(1) + ":" + REDACTION + "@",
                                  chunk)
            out.append(_SECRET_PAIR.sub(_mask_pair, chunk))
    return ";".join(out)


def _mask_pair(m):
    """Mask a secret pair; scan an exempt (AUTHENTICATION...) value again."""
    if _secret_name(m.group(1)):
        return m.group(1) + "=" + REDACTION
    return m.group(1) + "=" + _SECRET_PAIR.sub(_mask_pair, m.group(2))


def connection_facts(connection):
    """Pull (kind, workspace, dataset, dataset type) out of any CIM connection.

    Every lookup is a .get with a fallback. A CIMSqlQueryDataConnection has no
    Dataset member at all, because a query layer names a query and not a
    dataset. An extractor that indexes Dataset raises on the first query layer
    it meets and abandons the rest of the project.
    """
    if not isinstance(connection, dict):
        return ("unknown", "", "", "unknown")
    kind = connection.get("type") or "unknown"
    workspace = (connection.get("workspaceconnectionstring")
                 or connection.get("uri")
                 or connection.get("url")
                 or "")
    dataset = (connection.get("dataset")
               or connection.get("queryname")
               or connection.get("objectname")
               or "")
    dataset_type = (connection.get("datasettype")
                    or connection.get("objecttype")
                    or kind)
    return (kind,
            workspace if isinstance(workspace, str) else "",
            dataset if isinstance(dataset, str) else "",
            dataset_type if isinstance(dataset_type, str) else kind)


# Properties only a remote database connection string carries. DBCLIENT and
# DB_CONNECTION_PROPERTIES name the database platform and where to reach it; a
# file geodatabase string has neither.
REMOTE_MARKERS = frozenset(
    ("SERVER", "INSTANCE", "DBCLIENT", "DB_CONNECTION_PROPERTIES"))


def _connection_file(value):
    """True when a path names a database connection file, an .sde.

    The file only holds the address of a database. The database itself is not
    on the disk the file sits on, so the file being there proves nothing about
    the data, and the names that go with it are qualified like a server's.
    """
    return (value or "").strip().lower().endswith(".sde")


def _enterprise_props(workspace):
    """The properties of a workspace string that names an enterprise database."""
    props = parse_properties(workspace) if isinstance(workspace, str) else {}
    if REMOTE_MARKERS.intersection(props):
        return props
    if _connection_file(props.get("DATABASE")) or (
            isinstance(workspace, str) and "=" not in workspace
            and _connection_file(workspace)):
        return props
    return None


def workspace_path(workspace):
    """The filesystem path a workspace string points at, or None.

    A remote geodatabase carries a DATABASE property too, and there it is the
    name of a database on a server rather than a path. Treating it as a path
    reports every SDE layer on the server as MISSING, and the report becomes
    noise that nobody reads. A path that names an .sde connection file is not
    a path either. Finding the file says nothing about the database it points
    at, so the layer reads unknown, as one that spells out SERVER does.
    """
    workspace = (workspace or "").strip()
    if not workspace:
        return None
    # A URL of any scheme names a service, not a folder. Returning it as a path
    # would also copy a user:password@ into the path field, which is not redacted.
    if _SCHEME.match(workspace):
        return None
    if "=" not in workspace:
        return None if _connection_file(workspace) else workspace
    props = parse_properties(workspace)
    if REMOTE_MARKERS.intersection(props):
        return None
    database = props.get("DATABASE") or None
    # The same rule for a URL held in the DATABASE property.
    if database and (_SCHEME.match(database.strip())
                     or _connection_file(database)):
        return None
    return database


def _qualifier(name):
    """The database and owner parts in front of a geodatabase object name."""
    return [part.strip().lower() for part in name.split(".")[:-1]]


def split_findings(connection):
    """Why one connection's names disagree about which workspace holds the data.

    A layer in a feature dataset carries two names, `dataset` for the feature
    class and `featureDataset` for the container (Esri cim-spec,
    CIMFeatureDatasetDataConnection). In an enterprise geodatabase each name is
    qualified, as in Esri's sample 'TestDB.USER.RangerStations'. A repoint that
    rewrites one name or the connection string and leaves the other behind
    produces a layer whose names point at two databases, and a feature class
    cannot live in a feature dataset owned by someone else (this tool's
    judgement, not an Esri-documented rule). Both disagreements
    are findings:

    - the two qualified names differ in the parts they both carry, and
    - on a SQL Server connection, a name with a database part names a database
      other than the DATABASE property.

    A name with no "." is unqualified and proves nothing, so nothing is said
    about it. A file or folder workspace is never checked: its names are not
    qualified, and a shapefile or CAD name holds a "." for another reason. A
    workspace that is an .sde connection file counts as enterprise, with or
    without a SERVER property: the name-to-name comparison needs no database
    property. Only the database comparison needs one, and the file has none.
    """
    if not isinstance(connection, dict):
        return []
    props = _enterprise_props(connection.get("workspaceconnectionstring"))
    if props is None:
        return []
    names = []
    for label, key in (("dataset", "dataset"),
                       ("feature dataset", "featuredataset")):
        value = connection.get(key)
        if isinstance(value, str) and "." in value:
            names.append((label, value.strip()))
    findings = []
    if len(names) == 2:
        first, second = (_qualifier(value) for _label, value in names)
        shared = min(len(first), len(second))
        if first[-shared:] != second[-shared:]:
            findings.append("dataset %s and feature dataset %s name different "
                            "workspaces" % (names[0][1], names[1][1]))
    database = props.get("DATABASE", "").lower()
    sqlserver = (props.get("DBCLIENT", "").lower() == "sqlserver"
                 or props.get("INSTANCE", "").lower().startswith(
                     "sde:sqlserver"))
    if database and sqlserver:
        for label, value in names:
            parts = _qualifier(value)
            if len(parts) >= 2 and parts[0] != database:
                findings.append("%s %s is qualified for database %s, but the "
                                "connection names database %s"
                                % (label, value, parts[0], database))
    return findings


def split_unchecked(connection):
    """True when a feature dataset layer's names could not be compared.

    A remote layer in a feature dataset has two names to compare, and the
    comparison needs both to be qualified to the same depth. With one or both
    unqualified, or one lacking the database part, split_findings is silent, and silence reads as a clean layer. This is the
    signal that the silence means "could not tell". A file or folder workspace
    is not counted: its names are never qualified, so there is nothing to tell.
    """
    if not isinstance(connection, dict):
        return False
    if _enterprise_props(connection.get("workspaceconnectionstring")) is None:
        return False
    names = [connection.get(key) for key in ("dataset", "featuredataset")]
    if not all(isinstance(n, str) and n.strip() for n in names):
        return False
    if not all("." in n for n in names):
        return True
    # Two qualified names of unequal depth, such as warehouse2.GIS.Hydrants
    # against GIS.Water: the shorter one has no database part, so the layer is
    # compared on the owner alone and the feature dataset's database is unknown.
    first, second = (len(_qualifier(n)) for n in names)
    return first != second


def _nt_namespace(path):
    """The part after an NT namespace prefix (backslash, two question marks,
    backslash), or "" for any other path.

    That prefix spells a UNC share as the NT namespace does. Python 3.12 and
    earlier call such a path absolute and Windows contacts the host, so it is
    read as the network path it is. Python 3.13 calls it relative.
    """
    flat = path.replace("/", chr(92))
    if flat[:4] == chr(92) + "??" + chr(92):
        return flat[4:]
    return ""


def is_windows_absolute(path):
    r"""True for a drive-letter or UNC path, whatever host is reading it.

    os.path.isabs answers for the HOST, not for the path. On Linux it calls
    "C:\gis\parcels.gdb" relative and joins it onto the project home, inventing
    a path that was never in the document. That matters here because scanning a
    shared drive full of Windows-authored projects FROM a Linux file server is
    the case this tool exists for.
    """
    if not path:
        return False
    if path[:2] in ("//", chr(92) * 2) or _nt_namespace(path):
        return True
    return len(path) > 2 and path[1] == ":" and path[2] in ("/", chr(92))


def resolve(path, home, isabs=os.path.isabs):
    r"""Resolve a workspace path against the project home directory.

    A workspace of "DATABASE=..\commondata\parcels.gdb" is relative to the
    document, so it means nothing until you know which document it came out of.

    A Windows-absolute path is returned in Windows form on every host. It names
    a location on a Windows machine, and rewriting its separators to suit the
    reader would report a path that appears in no document.
    """
    if not path:
        return None
    # A drive prefix, with or without a separator after it. "C:parcels.gdb" is
    # drive-RELATIVE: it means parcels.gdb in whatever the current directory on
    # C: happens to be. Joining that onto the project home would assert a
    # location Windows itself does not promise, so it is left as written.
    if is_windows_absolute(path) or path[1:2] == ":":
        return ntpath.normpath(path)
    native = path.replace(chr(92), os.sep).replace("/", os.sep)
    if isabs(native):
        return os.path.normpath(native)
    return os.path.normpath(os.path.join(home, native))



def is_network_path(path):
    """True for a UNC path, whose existence check goes out over the wire."""
    if not path:
        return False
    if path.startswith("\\\\") or path.startswith("//"):
        return True
    # The NT spelling of a local drive is a local path. Every other NT name,
    # UNC or a device that leads to a share, may leave the machine.
    rest = _nt_namespace(path)
    return bool(rest) and rest[1:2] != ":"


def path_exists(path, stat=None):
    """True, False, or None when the stat failed for a reason other than absence.

    os.path.exists answers False for every stat failure, a refused read of a
    parent folder included, and the report then says MISSING about data that is
    there. Only "no such file or directory" means absent. A path that cannot
    exist, such as one holding a NUL character, is absent too.

    Windows reports a UNC host that does not answer as FileNotFoundError too,
    with winerror 53 (ERROR_BAD_NETPATH, "The network path was not found").
    That says nothing about the data, so it is unknown. Winerror 67
    (ERROR_BAD_NET_NAME) is a host that answered and has no such share: absent.
    """
    try:
        (stat or os.stat)(path)
    except FileNotFoundError as exc:
        return None if getattr(exc, "winerror", None) == 53 else False
    except (NotADirectoryError, ValueError):
        return False
    except OSError:
        return None
    return True


def check_presence(path, check_network, exists=path_exists,
                   windows=os.name == "nt"):
    """Presence for a resolved path: True, False, or None when not checked.

    A Windows path (drive letter or UNC) read on a POSIX host cannot be
    evaluated there: os.path.exists is always False for it, so every such layer
    came out MISSING on the file server. The honest verdict is unknown.

    A drive letter that is not mapped in the running session is unknown for the
    same reason: its root does not exist, so every path under it would read as
    gone when the host simply cannot see it.

    A UNC stat against a server that is already switched off blocks for the full
    SMB timeout. Three hundred layers pointed at a decommissioned box turn a
    scan into an afternoon, so the network check is opt in.
    """
    if path is None:
        return None
    if not windows and (is_windows_absolute(path) or path[1:2] == ":"):
        return None
    if is_network_path(path) and not check_network:
        return None
    if windows and path[1:2] == ":" and not exists(path[:2] + chr(92)):
        # A drive letter this session does not have, such as a user's mapped
        # share seen from a scheduled task, cannot be evaluated either.
        return None
    found = exists(path)
    return None if found is None else bool(found)


def not_cim_note(path):
    """The note for a file type cimscan names and refuses, or None.

    An .sde given to the CIM parser failed with "not well-formed (invalid
    token)", which is true and tells the user nothing. The decision is on the
    extension alone, so the file is never opened: an .sde can hold a saved
    credential and none of its bytes are needed to name it.
    """
    return NOT_CIM.get(os.path.splitext(path or "")[1].lower())


def dataset_in_catalog(catalog, dataset):
    """Whether a file geodatabase catalog names a dataset: True, False, or None.

    The catalog is the geodatabase's first table, a00000001.gdbtable. A row's
    Name is a string stored as its byte length and then its characters. The
    open file geodatabase format description calls the encoding "UTF-8 ?" and
    says a flag in the table header selects UTF-8 or UTF-16, so both spellings
    are tried. The entry is looked for with its length byte in front, so
    "Parcels" is not found inside "Parcels_old". A catalog that does not list
    itself, GDB_SystemCatalog, in either spelling is not one this reads. A name
    that is not ASCII cannot be matched here. Each of those answers None. A
    dropped row can leave its bytes behind, so True means "listed or recently
    dropped" and False means "not listed". The length is a varuint, one byte
    below 128 and two above.
    """
    name = (dataset or "").rsplit(".", 1)[-1].strip()
    if catalog is None or not name or not name.isascii():
        return None
    catalog = catalog.lower()
    for encoding in ("utf-8", "utf-16-le"):
        def listed(text):
            raw = text.encode(encoding)
            size = len(raw)
            head = bytes([size]) if size < 128 else bytes(
                [size & 0x7F | 0x80, size >> 7])
            return head + raw in catalog
        if listed("gdb_systemcatalog"):
            return listed(name.lower())
    return None


def read_catalog(path):
    """The bytes of a file geodatabase's catalog table, or None if unreadable."""
    try:
        with open(os.path.join(path, "a00000001.gdbtable"), "rb") as handle:
            return handle.read()
    except OSError:
        return None


# Dataset names that are a file in a folder workspace. A shapefile layer names
# its dataset with or without the extension, so a name that ends in one of
# these, or any name on a Shapefile workspace, is looked for as a file.
FILE_DATASET_EXTENSIONS = (".shp", ".dbf", ".csv", ".txt")


def dataset_files(dataset, factory):
    """The file names a folder workspace must hold for this dataset, or ().

    An empty tuple means "not a file dataset, ask nothing about it". The
    folder check applies to a name with a file extension, or to any name on a
    Shapefile workspace, where "roads" means roads.shp (a standalone table
    means roads.dbf). A name with a path separator is not looked for.
    """
    name = (dataset or "").strip().lower()
    if not name or "/" in name or chr(92) in name:
        return ()
    if name.endswith(FILE_DATASET_EXTENSIONS):
        return (name,)
    if str(factory or "").strip().lower() == "shapefile":
        return (name + ".shp", name + ".dbf")
    return ()


def dataset_in_folder(listing, wanted):
    """Whether a folder holds one of the wanted files: True, False, or None.

    The listing is the folder's lower-cased file names, or None when the folder
    could not be listed. Windows file names ignore case, so the match does too.
    """
    if listing is None:
        return None
    return any(name in listing for name in wanted)


def read_folder(path):
    """The lower-cased file names in a folder, or None if it cannot be listed."""
    try:
        return frozenset(name.lower() for name in os.listdir(path))
    except OSError:
        return None


def is_cim_root(root):
    """True for a decoded document whose root object names a CIM type.

    Valid JSON is not a CIM document. A settings file renamed .lyrx parses,
    holds no layers, and reads as a project with nothing to report.
    """
    return isinstance(root, dict) and str(root.get("type", "")).startswith("CIM")


def find_connection(node):
    """The first connection object inside a layer, not counting child layers.

    Descending into child layers here would credit a group layer with its first
    child's source, so the keys that hold child layers are skipped and the walk
    visits them separately.
    """
    if not isinstance(node, dict):
        return None
    for key in sorted(node.keys()):
        if key in ("layers", "standalonetables", "layerdefinitions"):
            continue
        value = node[key]
        if isinstance(value, dict):
            if "connection" in str(value.get("type", "")).lower():
                return value
            found = find_connection(value)
            if found is not None:
                return found
    return None


def leaf_connections(connection):
    """The connections that name a real source, descending through a join.

    A joined layer is a CIMRelQueryTableDataConnection that holds no workspace
    of its own. Its sourceTable and destinationTable are the data connections
    (Esri cim-spec, CIMVectorLayers.md). Reporting only the wrapper printed the
    layer as "no workspace" and hid the server a --filter was looking for. A
    connection with no connection nested inside it is its own leaf, and None
    (a layer with no connection found) is returned as it came.
    """
    if not isinstance(connection, dict):
        return [connection]
    leaves = []
    for key in sorted(connection):
        for value in as_list(connection[key]):
            if isinstance(value, dict) and "connection" in str(
                    value.get("type", "")).lower():
                leaves.extend(leaf_connections(value))
    return leaves or [connection]


def _reference_name(text):
    """Strip the CIMPATH prefix a reference or a .lyrx uri may carry.

    A zip part is keyed by its entry name, "Map/a.xml", while a .lyrx keys the
    same layer by its uri, "CIMPATH=layer.xml". Both sides are stripped so one
    lookup serves both.
    """
    return text.rsplit("CIMPATH=", 1)[-1].lstrip("/")


def part_key(parts, reference):
    """Resolve a CIMPATH reference to a part name, ignoring case.

    Pro writes "Map/36ceb....xml" into one part of a project and "map/map.xml"
    into another, and a zip stores both spellings verbatim. A case-sensitive
    lookup finds neither half the time, drops those layers, and reports a
    project as holding fewer sources than it holds. That shortfall is worse than
    an error, because the report still looks like a report.
    """
    if not isinstance(reference, str) or not reference:
        return None
    if reference in parts:
        return reference
    name = _reference_name(reference)
    if name in parts:
        return name
    wanted = name.lower()
    matches = sorted(k for k in parts if _reference_name(k).lower() == wanted)
    return matches[0] if matches else None


def as_list(value):
    """CIM writes a one-element array as a bare value often enough to matter."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _part_name(definition, fallback):
    """The uri a layer part is filed under, or the fallback when it is no string.

    A uri that is a list or a number cannot key a dict, and Pro never writes one.
    """
    uri = definition.get("uri")
    return uri if isinstance(uri, str) and uri else fallback


def document_parts(root):
    """Split one parsed JSON document into (parts, roots).

    A .lyrx keeps its layers in a flat layerDefinitions array and references
    them by uri, which is the same indirection the zip performs with CIMPATH.
    Both reduce to a name-to-node table plus a list of entry points, so one
    walker handles both.

    A .mapx names its map "mapDefinition" and a .pagx names its layout
    "layoutDefinition", both singular, and both keep their standalone tables in
    standaloneTableDefinitions. Indexing only the plural arrays left the map out
    of the part table, so every layer in a .mapx lost the map it belongs to and
    every standalone table it referenced was dropped from the report without a
    note. A source nobody printed is the failure this tool exists to prevent.
    """
    if not isinstance(root, dict):
        return ({}, [])
    parts = {}
    for key in ("layerdefinitions", "mapdefinitions",
                "standalonetabledefinitions"):
        for index, definition in enumerate(as_list(root.get(key))):
            if isinstance(definition, dict):
                parts[_part_name(definition, "%s#%d" % (key, index))] = definition
    for key in ("mapdefinition", "layoutdefinition"):
        definition = root.get(key)
        if isinstance(definition, dict):
            parts[_part_name(definition, key)] = definition
    if not parts:
        # The sentinel is named, not empty. part_key refuses an empty reference,
        # because a layer with no uri must not match a part, so an empty
        # sentinel resolved to nothing and a document holding its layer at the
        # root reported no sources at all.
        return ({DOCUMENT_ROOT: root}, [DOCUMENT_ROOT])
    roots = [r for r in as_list(root.get("layers")) if isinstance(r, str)]
    return (parts, roots or sorted(parts))


def text_elements(elements, path, hidden):
    """Yield a content row for each text and map frame of a layout."""
    for element in as_list(elements):
        if not isinstance(element, dict):
            continue
        name = "%s > %s" % (path, element.get("name") or "(unnamed)")
        why = hidden or hidden_reason(element, "visible")
        graphic = element.get("graphic")
        if isinstance(graphic, dict) and isinstance(graphic.get("text"), str):
            yield content_row("text", name, why, graphic["text"])
        elif element.get("type") == "CIMMapFrame":
            yield content_row("map frame", name, why)
        for row in text_elements(element.get("elements"), name, why):
            yield row


def hidden_reason(node, key):
    """"hidden" when the flag is off. Pro writes false; XML gives a string. A
    node without the flag, such as a standalone table, is not called hidden."""
    return "hidden" if "%s" % node.get(key) in ("False", "false") else ""


def content_row(kind, path, hidden="", text=""):
    """One --contents row. A query or a text can hold a connection string, so
    it is masked here, and a line break in it becomes a space."""
    return {"kind": kind, "path": path, "hidden": hidden,
            "text": redact(" ".join(text.split()))}


def describe_node(node, path, hidden):
    """The --contents rows of one map, layout, layer or table, not its
    children: the queries in use, the saved ones, and a query layer's SQL."""
    cim_type = str(node.get("type", ""))
    kind = {"CIMMap": "map", "CIMLayout": "layout",
            "CIMStandaloneTable": "table"}.get(cim_type)
    if not kind and not cim_type.endswith("Layer"):
        return []
    rows = [content_row(kind or "layer", path, hidden)]
    if kind == "layout":
        return rows + list(text_elements(node.get("elements"), path, hidden))
    table = node.get("featuretable")
    table = table if isinstance(table, dict) else node
    query = table.get("definitionexpression")
    active = table.get("definitionexpressionname")
    if isinstance(query, str) and query:
        rows.append(content_row("query", path, hidden, query))
    for choice in as_list(table.get("definitionfilterchoices")):
        if isinstance(choice, dict) and choice.get("name") != active \
                and isinstance(choice.get("definitionexpression"), str):
            rows.append(content_row(
                "saved query", "%s > %s" % (path, choice.get("name")), hidden,
                choice["definitionexpression"]))
    for leaf in leaf_connections(find_connection(node)):
        if isinstance(leaf, dict) and isinstance(leaf.get("sqlquery"), str):
            rows.append(content_row("sql", path, hidden, leaf["sqlquery"]))
    return rows


def walk_layers(parts, roots, visited=None, dangling=None, contents=None):
    """Return (container, name, node) for every layer reachable from the roots.

    Recursion is what finds a layer buried three group layers deep. Both
    serialisations nest: XML references a child by CIMPATH, JSON references one
    by uri or embeds it inline, so a string is resolved and a dict is descended.

    The caller may hand in its own visited set to continue an earlier walk. A
    second walk that starts with an empty one reports every part the first walk
    already reached, which is how a layer held by a map and by an unreferenced
    group part was counted twice.

    A reference that names no part is appended to the optional dangling list. A
    damaged project drops those layers, and dropping them without a word reads
    as a project with nothing to report.

    The optional contents list collects the --contents rows on the same walk.
    """
    found = []
    if visited is None:
        visited = set()

    def visit(reference, container, depth, path="", hidden=""):
        if depth > MAX_NESTING_DEPTH:
            return
        node = reference
        if isinstance(reference, str):
            key = part_key(parts, reference)
            if key is None:
                if dangling is not None and reference:
                    dangling.append(reference)
                return
            if key in visited:
                return
            visited.add(key)
            node = parts[key]
        if not isinstance(node, dict):
            return
        cim_type = str(node.get("type", ""))
        name = node.get("name") or "(unnamed)"
        if not isinstance(name, str):
            name = "(unnamed)"
        path = "%s > %s" % (path, name) if path else name
        if contents is not None:
            own = hidden_reason(node, "visibility")
            contents.extend(describe_node(node, path, own or hidden))
            hidden = "hidden by a group" if own or hidden else ""
        if cim_type in ("CIMMap", "CIMLayout"):
            container = name
        else:
            found.append((container, name, node))
        for key in ("layers", "standalonetables"):
            for child in as_list(node.get(key)):
                visit(child, container, depth + 1, path, hidden)

    for root in roots:
        visit(root, "", 0)
    return found, visited


def collect_sources(document, parts, roots, home, check_network,
                    exists=path_exists, catalog=read_catalog, dangling=None,
                    listing=read_folder, contents=None):
    """Turn a parsed document into its Source records.

    Maps are walked first so every layer is attributed to the map that holds it,
    then any part left unvisited is swept up. An unreferenced layer part is
    still a live reference to a database, and a decommissioning plan that skips
    it is wrong.

    A file geodatabase that is there is also asked whether it lists the dataset,
    because a dropped feature class leaves the folder behind. A folder workspace
    is asked whether it still holds the shapefile or table file the layer names,
    because a deleted shapefile leaves the folder behind too.
    """
    sources = []
    map_roots = [n for n in sorted(parts)
                 if isinstance(parts[n], dict)
                 and str(parts[n].get("type", "")) in ("CIMMap", "CIMLayout")]
    layers, visited = walk_layers(parts, map_roots + list(roots),
                                  dangling=dangling, contents=contents)

    leftovers = [n for n in sorted(parts) if n not in visited]
    if leftovers:
        # The same visited set, or a layer that a map and an unreferenced group
        # part both reference comes back twice and inflates every count below.
        extra, _visited = walk_layers(parts, leftovers, visited, dangling,
                                      contents)
        layers.extend(extra)

    for container, name, node in layers:
        connection = find_connection(node)
        if connection is None:
            continue
        for leaf in leaf_connections(connection):
            kind, workspace, dataset, dataset_type = connection_facts(leaf)
            path = resolve(workspace_path(workspace), home)
            present = check_presence(path, check_network, exists)
            if present and path.lower().endswith(".gdb") and dataset:
                present = dataset_in_catalog(catalog(path), dataset)
            elif present and dataset:
                wanted = dataset_files(dataset, leaf.get("workspacefactory"))
                if wanted:
                    present = dataset_in_folder(listing(path), wanted)
            sources.append(Source(
                document=document,
                container=container or "(no map)",
                layer=name,
                kind=kind,
                dataset=dataset,
                dataset_type=dataset_type,
                workspace=redact(workspace),
                path=redact(path) if path else path,
                present=present,
                split=split_findings(leaf),
                split_unchecked=split_unchecked(leaf),
            ))
    return sources


def group_by_workspace(sources):
    """Collapse sources onto the workspaces they share, for the plan rows.

    Four layers on one .sde are one decommissioning decision, not four. The key
    is the redacted workspace string, so two connections differing only in a
    stored password still group together, which is what you want.

    The resolved path is part of the key as well. Two projects both saying
    "DATABASE=..\\commondata\\x.gdb" mean two different folders, and keying on
    the text alone merged them into one row carrying whichever verdict came
    first. A geodatabase that was gone then hid behind a row reading "present",
    which is the one answer this tool exists not to give.

    The verdict is part of the key too: two datasets in one file geodatabase can
    differ, one listed and one dropped, and a row cannot carry both words.
    """
    groups = {}
    for source in sources:
        name = source.workspace or "(no workspace)"
        key = (name, source.path or "", source.state)
        entry = groups.get(key)
        if entry is None:
            entry = {"workspace": name, "path": source.path,
                     "state": source.state, "count": 0, "layers": []}
            groups[key] = entry
        entry["count"] += 1
        entry["layers"].append(source.layer)
    return [groups[k] for k in sorted(groups)]


def matches_filter(source, text):
    """Case-insensitive substring match over the fields worth grepping."""
    if not text:
        return True
    needle = text.lower()
    # A split finding names the feature dataset, which no other field holds, so
    # a grep for the old server must still reach the layer that kept its name.
    for field in ((source.workspace, source.path, source.dataset,
                   source.layer, source.container, source.kind)
                  + tuple(source.split)):
        if field and needle in str(field).lower():
            return True
    return False


def layer_signature(node):
    """The five things a .lyrx pull request is actually about."""
    outer = find_connection(node)
    kind = connection_facts(outer)[0]
    container = " + ".join(
        leaf["featuredataset"] for leaf in leaf_connections(outer)
        if isinstance(leaf, dict)
        and isinstance(leaf.get("featuredataset"), str))
    source = " + ".join(
        "%s|%s" % (redact(w), d) for _k, w, d, _t in
        (connection_facts(leaf) for leaf in leaf_connections(outer)))
    feature_table = node.get("featuretable")
    query = ""
    if isinstance(feature_table, dict):
        query = feature_table.get("definitionexpression") or ""
    renderer = node.get("renderer")
    field = ""
    if isinstance(renderer, dict):
        field = renderer.get("field") or ""
        if not field:
            field = ", ".join(str(f) for f in as_list(renderer.get("fields")))
    return {
        "source": source,
        "featureDataset": container,
        "connection": kind,
        "definitionQuery": query,
        "rendererField": field,
    }


def diff_documents(before, after, dangling=None):
    """Semantic differences between two parsed layer documents.

    A .lyrx is a whole JSON document for one layer, and a real one
    runs to hundreds of lines. Re-saving one in Pro rewrites its uri, so a
    textual diff reports a change even when nothing a reviewer cares about
    moved. These five fields are what the review is actually about.

    Like a scan, the walk sweeps up a layer part that no root names, and it
    appends a reference that names no part to the optional dangling list. A
    stale root list otherwise hides every layer, and a repoint then reads as
    no difference.
    """
    def summaries(root):
        parts, roots = document_parts(root)
        layers, visited = walk_layers(parts, roots, dangling=dangling)
        leftovers = [n for n in sorted(parts) if n not in visited]
        if leftovers:
            extra, _visited = walk_layers(parts, leftovers, visited, dangling)
            layers.extend(extra)
        out = {}
        seen = {}
        for _container, name, node in layers:
            # Two layers may share a name. Keyed on the name alone, the later
            # one overwrote the earlier and a repoint of the first vanished.
            seen[name] = seen.get(name, 0) + 1
            key = name if seen[name] == 1 else "%s (#%d)" % (name, seen[name])
            out[key] = layer_signature(node)
        return out

    old, new = summaries(before), summaries(after)
    labels = [("source", "source repointed"),
              ("featureDataset", "feature dataset changed"),
              ("definitionQuery", "definition query changed"),
              ("rendererField", "renderer field changed"),
              ("connection", "connection type changed")]
    changes = []
    for name in sorted(set(old) | set(new)):
        if name not in new:
            changes.append(("layer removed", name, name, ""))
            continue
        if name not in old:
            changes.append(("layer added", name, "", name))
            continue
        for key, label in labels:
            if old[name][key] != new[name][key]:
                changes.append((label, name, old[name][key], new[name][key]))
    return changes


# ------------------------------------------------------------ documents on disk

def read_parts(path):
    """Return {part name: bytes} for one document. Raises on an unreadable one.

    A zipped document is recognised by its signature, not by its extension. An
    .aprx is a zip of CIM parts (JSON parts from Pro 3.6, XML in older files); a
    .lyrx, .mapx or .pagx is bare CIM JSON on disk and is not zipped at all.
    Assuming otherwise fails on half the tree.
    """
    with open(path, "rb") as handle:
        signature = handle.read(2)
    if signature == b"PK":
        with zipfile.ZipFile(path) as archive:
            return dict(
                (name, archive.read(name)) for name in archive.namelist()
                if name.lower().endswith(CIM_PART_EXTENSIONS))
    with open(path, "rb") as handle:
        return {os.path.basename(path): handle.read()}


def scan_document(path, check_network=False, exists=path_exists):
    """Scan one document. Never raises; an unreadable one becomes UNSUPPORTED."""
    home = os.path.dirname(os.path.abspath(path))
    named = not_cim_note(path)
    if named:
        return Document(path, UNSUPPORTED, [], [named])
    try:
        raw_parts = read_parts(path)
    except Exception as exc:
        return Document(path, UNSUPPORTED, [], ["could not open: %s" % exc])

    notes = []
    parsed = {}
    for name in sorted(raw_parts):
        try:
            parsed[name] = parse_cim(raw_parts[name])
        except Exception as exc:
            notes.append("part %s did not parse: %s" % (name, exc))

    if not raw_parts:
        notes.append("no CIM parts found inside the document")

    if len(parsed) == 1 and not list(parsed)[0].lower().endswith(".xml"):
        # A single JSON document carries its own part table inside itself.
        root = list(parsed.values())[0]
        # Valid JSON is not the same thing as a CIM document. A settings file
        # renamed .lyrx parses, holds no layers, and used to be reported OK with
        # no sources, which reads exactly like a project with nothing broken.
        if not is_cim_root(root):
            notes.append("the root object is not a CIM document")
        parts, roots = document_parts(root)
    else:
        if parsed and not any(is_cim_root(p) for p in parsed.values()):
            notes.append("no part is a CIM document")
        parts, roots = parsed, sorted(parsed)

    dangling, contents = [], []
    sources = collect_sources(path, parts, roots, home, check_network, exists,
                              dangling=dangling, contents=contents)
    for reference in sorted(set(dangling)):
        notes.append("a layer reference names no part of the document: %s"
                     % reference)

    # A document with an unparsed part is UNSUPPORTED even when some layers were
    # read, because the sources reported are a floor and not the whole truth.
    return Document(path, UNSUPPORTED if notes else OK, sources, notes,
                    contents)


def shown_contents(document, text):
    """The --contents rows that --filter keeps."""
    needle = (text or "").lower()
    return [row for row in document.contents
            if needle in " ".join(row.values()).lower()]


def find_documents(root, unreadable=None):
    """Every ArcGIS Pro document under root, or root itself when it is a file.

    A folder the walk cannot list is appended to unreadable as the OSError the
    operating system raised for it. Without onerror= os.walk swallows that
    error, so a denied folder and an empty one look identical: fewer documents,
    no message, clean exit. That is the same lie as reporting zero sources for a
    document nobody could open, and the docstring at the top of this file says
    this tool refuses to tell it.
    """
    if os.path.isfile(root):
        return [root]
    if unreadable is None:
        unreadable = []
    found = []
    for folder, _dirs, files in os.walk(root, onerror=unreadable.append):
        for name in sorted(files):
            if name.lower().endswith(DOCUMENT_EXTENSIONS + PACKAGE_EXTENSIONS):
                found.append(os.path.join(folder, name))
    return sorted(found)


# ------------------------------------------------------------------- reporting

def report_lines(documents, text_filter=None, unreadable=(), contents=False):
    """Render the scan as the lines the CLI prints."""
    lines = []
    total, missing, unknown, unsupported, split_total = 0, 0, 0, 0, 0
    unchecked = 0
    everything = []

    for document in documents:
        shown = [s for s in document.sources if matches_filter(s, text_filter)]
        everything.extend(shown)
        rows = shown_contents(document, text_filter) if contents else []
        if document.status == UNSUPPORTED:
            unsupported += 1
        elif not shown and not rows and text_filter:
            # A filtered-out document stays quiet. An UNSUPPORTED one never
            # does: you cannot grep a document that nobody could read.
            continue
        lines.append("== %s  [%s]" % (document.path, document.status))
        for note in document.notes:
            lines.append("   ! %s" % note)
        for source in shown:
            total += 1
            if source.state == MISSING:
                missing += 1
            elif source.state == UNKNOWN:
                unknown += 1
            if source.split_unchecked:
                unchecked += 1
            lines.append("   %-8s %-34s %-24s %s" % (
                source.state,
                ("%s > %s" % (source.container, source.layer))[:34],
                (source.dataset or "(no dataset)")[:24],
                source.workspace or "(no workspace)"))
            for finding in source.split:
                split_total += 1
                lines.append("   ! split workspace: %s" % finding)
        if not shown:
            lines.append("   (no data sources read)")
        for row in rows:
            lines.append("   %-11s %s%s%s" % (
                row["kind"], row["path"],
                "  [%s]" % row["hidden"] if row["hidden"] else "",
                ": " + row["text"] if row["text"] else ""))
        lines.append("")

    groups = group_by_workspace(everything)
    lines.append("workspaces: %d source(s) across %d workspace(s)"
                 % (len(everything), len(groups)))
    for group in groups:
        # A relative workspace reads the same in every project, so the resolved
        # path is what tells two rows apart now that they no longer merge.
        label = group["workspace"]
        if group["path"] and group["path"] != label:
            label = "%s  -> %s" % (label, group["path"])
        lines.append("   %4d  %-8s %s"
                     % (group["count"], group["state"], label))
    lines.append("")
    if split_total:
        lines.append("split workspaces: %d finding(s). The names of a layer "
                     "disagree about where its data lives." % split_total)
        lines.append("")
    if unchecked:
        lines.append("split check: %d feature dataset layer(s) had unqualified "
                     "or unequally qualified names and could not be "
                     "compared, which is not the same as clean." % unchecked)
        lines.append("")
    for error in unreadable:
        # Named, not only counted: what the scan does not cover is the part of
        # the tree you have to go and look at yourself.
        lines.append("!! cannot list %s: %s" % (error.filename, error.strerror))
    lines.append("%d document(s), %d OK, %d UNSUPPORTED, %d source(s), "
                 "%d missing, %d unknown, %d unreadable directory(s)"
                 % (len(documents), len(documents) - unsupported, unsupported,
                    total, missing, unknown, len(unreadable)))
    return [printable(line) for line in lines]


def unverified_sources(documents, text_filter=None, states=(UNKNOWN,)):
    """How many shown sources are in one of the given states, the exit-3 count.

    Exit 0 must not mean "nobody could tell". A scan of nothing but remote
    databases reads every source as unknown, so any unknown source ends the run
    with exit 3. --strict adds MISSING to the states that count.
    """
    return sum(1 for d in documents for s in d.sources
               if matches_filter(s, text_filter) and s.state in states)


def json_report(documents, text_filter=None, root=None, unreadable=(),
                contents=False):
    """The --json payload, filtered the way the text report is.

    --filter reached the workspace summary but not the document list, so the
    two output modes disagreed about what the filter meant. Shape and filtering
    both live here now, which is also what lets the self-test cover them.
    """
    shown = [s for d in documents for s in d.sources
             if matches_filter(s, text_filter)]
    payload = []
    for document in documents:
        entry = document.to_dict()
        entry["sources"] = [s.to_dict() for s in document.sources
                            if matches_filter(s, text_filter)]
        if contents:
            entry["contents"] = shown_contents(document, text_filter)
        payload.append(entry)
    return {"root": root,
            "documents": payload,
            "workspaces": group_by_workspace(shown),
            "missing_sources": sum(1 for s in shown if s.state == MISSING),
            "unknown_sources": sum(1 for s in shown if s.state == UNKNOWN),
            "split_unchecked_sources": sum(1 for s in shown
                                           if s.split_unchecked),
            "unreadable_directories": [e.filename for e in unreadable]}


def diff_lines(changes):
    """Render a semantic diff as the lines the CLI prints."""
    if not changes:
        return ["no semantic difference: source, feature dataset, definition "
                "query, renderer field and connection type all match"]
    lines = []
    for kind, layer, before, after in changes:
        lines.append("%s: %s" % (kind, layer))
        if before:
            lines.append("   before: %s" % before)
        if after:
            lines.append("   after:  %s" % after)
    lines.append("")
    lines.append("%d change(s)" % len(changes))
    return [printable(line) for line in lines]


# ------------------------------------------------------------------ self-test
# The fixtures below are written the way Pro writes them, including the case
# collision and the query layer with no Dataset. They build in a temp directory
# with zipfile, so the whole self-test runs on a bare python3.

FIXTURE_NS = ('xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
              'xmlns:typens="http://www.esri.com/schemas/ArcGIS/2.9.0"')

FIXTURE_SDE = ("SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DATABASE=warehouse1;"
               "USER=viewer;PASSWORD=hunter2;AUTHENTICATION_MODE=DBMS")

FIXTURE_GDB = "DATABASE=..\\commondata\\parcels.gdb"

# The property set Pro writes into a document for a saved .sde connection that
# stores its credential: the whole set, in the order Pro emits it, with both
# password blobs. The short FIXTURE_SDE above is the readable one; this is the
# shape the redaction actually meets on a shared drive. Every value is made up:
# the two blobs keep only the "00022e68" header, then count 0123456789.
FIXTURE_SDE_REAL = (
    "ENCRYPTED_PASSWORD=00022e680123456789012345;"
    "ENCRYPTED_PASSWORD_UTF8=00022e680123456789ab;"
    "SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1\\SQLEXPRESS;"
    "DBCLIENT=sqlserver;DB_CONNECTION_PROPERTIES=dbhost1\\SQLEXPRESS;"
    "DATABASE=warehouse1;USER=viewer_acct;AUTHENTICATION_MODE=DBMS;"
    "BRANCH=sde.DEFAULT;VERSION=sde.DEFAULT")


def _fixture_layer_xml(name, dataset, workspace):
    return (
        '<CIMFeatureLayer xsi:type="typens:CIMFeatureLayer" %s>'
        '<Name>%s</Name>'
        '<FeatureTable xsi:type="typens:CIMFeatureTable">'
        '<DataConnection xsi:type="typens:CIMStandardDataConnection">'
        '<WorkspaceConnectionString>%s</WorkspaceConnectionString>'
        '<WorkspaceFactory>FileGDB</WorkspaceFactory>'
        '<Dataset>%s</Dataset>'
        '<DatasetType>esriDTFeatureClass</DatasetType>'
        '</DataConnection></FeatureTable></CIMFeatureLayer>'
        % (FIXTURE_NS, name, workspace, dataset))


def _fixture_group_xml(name, children):
    strings = "".join("<String>CIMPATH=%s</String>" % c for c in children)
    return (
        '<CIMGroupLayer xsi:type="typens:CIMGroupLayer" %s>'
        '<Name>%s</Name>'
        '<Layers xsi:type="typens:ArrayOfString">%s</Layers>'
        '</CIMGroupLayer>' % (FIXTURE_NS, name, strings))


def _build_fixture_aprx(target):
    """A real zip of CIM XML parts, built with zipfile.

    Pro 3.6 writes JSON parts; _build_fixture_aprx_json covers that layout.
    """
    archive = zipfile.ZipFile(target, "w")
    try:
        # The case collision Pro really produces: map/ beside Map/.
        archive.writestr(
            "map/map.xml",
            '<CIMMap xsi:type="typens:CIMMap" %s><Name>Planning</Name>'
            '<Layers xsi:type="typens:ArrayOfString">'
            '<String>CIMPATH=Map/group1.xml</String>'
            '<String>CIMPATH=Map/query.xml</String>'
            '</Layers>'
            '<StandaloneTables xsi:type="typens:ArrayOfString">'
            '<String>CIMPATH=Map/table.xml</String>'
            '</StandaloneTables></CIMMap>' % FIXTURE_NS)
        archive.writestr("Map/group1.xml",
                         _fixture_group_xml("Level1", ["Map/group2.xml"]))
        archive.writestr("Map/group2.xml",
                         _fixture_group_xml("Level2", ["Map/group3.xml"]))
        archive.writestr("Map/group3.xml", _fixture_group_xml(
            "Level3", ["Map/deep.xml", "Map/sde_a.xml", "Map/sde_b.xml",
                       "Map/sde_c.xml", "Map/sde_d.xml"]))
        archive.writestr("Map/deep.xml", _fixture_layer_xml(
            "Buried Parcels", "Parcels", FIXTURE_GDB))
        for suffix in "abcd":
            archive.writestr("Map/sde_%s.xml" % suffix, _fixture_layer_xml(
                "Zoning %s" % suffix.upper(), "GIS.Zoning_%s" % suffix,
                FIXTURE_SDE))
        archive.writestr(
            "Map/query.xml",
            '<CIMFeatureLayer xsi:type="typens:CIMFeatureLayer" %s>'
            '<Name>Permits Query</Name>'
            '<FeatureTable xsi:type="typens:CIMFeatureTable">'
            '<DataConnection xsi:type="typens:CIMSqlQueryDataConnection">'
            '<WorkspaceConnectionString>%s</WorkspaceConnectionString>'
            '<QueryName>PermitsThisYear</QueryName>'
            '<SqlQuery>select * from permits</SqlQuery>'
            '</DataConnection></FeatureTable></CIMFeatureLayer>'
            % (FIXTURE_NS, FIXTURE_SDE))
        archive.writestr(
            "Map/table.xml",
            '<CIMStandaloneTable xsi:type="typens:CIMStandaloneTable" %s>'
            '<Name>Owner Lookup</Name>'
            '<DataConnection xsi:type="typens:CIMStandardDataConnection">'
            '<WorkspaceConnectionString>%s</WorkspaceConnectionString>'
            '<Dataset>Owners</Dataset>'
            '<DatasetType>esriDTTable</DatasetType>'
            '</DataConnection></CIMStandaloneTable>'
            % (FIXTURE_NS, FIXTURE_GDB))
    finally:
        archive.close()
    return target


def _build_fixture_aprx_json(target):
    """An .aprx laid out the way ArcGIS Pro 3.6 writes one: a zip of JSON parts.

    The part names follow a Blank.aprx saved by Pro 3.6: map/map.json,
    Map/<id>.json, Index.json, GISProject.json and one DocumentInfo.xml. The
    content is synthetic.
    """
    layer = {
        "type": "CIMFeatureLayer", "name": "Roads", "uRI": "CIMPATH=Map/a1b2.json",
        "featureTable": {"type": "CIMFeatureTable", "dataConnection": {
            "type": "CIMStandardDataConnection",
            "workspaceConnectionString": FIXTURE_SDE,
            "workspaceFactory": "SDE", "dataset": "GIS.Roads",
            "datasetType": "esriDTFeatureClass"}}}
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("map/map.json", json.dumps({
            "type": "CIMMap", "name": "Transport", "uRI": "CIMPATH=map/map.json",
            "layers": ["CIMPATH=Map/a1b2.json"]}))
        archive.writestr("Map/a1b2.json", json.dumps(layer))
        archive.writestr("Index.json", json.dumps({"type": "CIMIndex"}))
        archive.writestr("GISProject.json", json.dumps({
            "type": "CIMProject", "name": "Transport"}))
        archive.writestr("DocumentInfo.xml", "<DocumentInfo><Title>Transport"
                         "</Title></DocumentInfo>")
    return target


def _deny_read(path):
    """Make path unlistable for this user and return the undo. Self-test only.

    The walk hardening cannot be asserted against a mock, because os.walk calls
    onerror= only when the operating system actually refuses. Windows needs an
    ACL, since a chmod there sets the read-only flag and the folder still lists;
    POSIX needs the chmod, since it has no icacls. Neither needs admin rights.

    The denied right is (RD), list-directory, and not the (RX) an ACL example
    usually reaches for. (RX) also denies READ_CONTROL, and the owner cannot
    then read the folder's own ACL back: icacls /remove:d returns 5, the undo
    below never runs, and the temporary folder outlives the self-test.
    """
    import getpass
    import subprocess

    if os.name == "nt":
        user = getpass.getuser()

        def icacls(*flags):
            subprocess.check_output(["icacls", path] + list(flags),
                                    stderr=subprocess.STDOUT)

        icacls("/deny", "%s:(RD)" % user)
        return lambda: icacls("/remove:d", user)
    os.chmod(path, 0o000)
    return lambda: os.chmod(path, 0o700)


def _fixture_lyrx(dataset, query, field, name="Events"):
    """Bare CIM JSON on disk, the shape a real .lyrx has. Not zipped."""
    return json.dumps({
        "type": "CIMLayerDocument",
        "version": "2.9.0",
        "layers": ["CIMPATH=layer.xml"],
        "layerDefinitions": [{
            "type": "CIMFeatureLayer",
            "name": name,
            "uri": "CIMPATH=layer.xml",
            "featureTable": {
                "type": "CIMFeatureTable",
                "definitionExpression": query,
                "dataConnection": {
                    "type": "CIMStandardDataConnection",
                    "workspaceConnectionString": "DATABASE=..\\events.gdb",
                    "workspaceFactory": "FileGDB",
                    "dataset": dataset,
                    "datasetType": "esriDTFeatureClass",
                },
            },
            "renderer": {"type": "CIMClassBreaksRenderer", "field": field},
        }],
    })


def _fixture_mapx():
    """A .mapx: CIM JSON whose map is one object, not an array.

    Written the way the CIM serialiser writes it, including the "uRI" spelling a
    saved .lyrx uses, and a standalone table the map holds by
    reference. Both are what a .mapx has and a .lyrx does not.
    """
    return json.dumps({
        "type": "CIMMapDocument",
        "version": "3.5.0",
        "mapDefinition": {
            "type": "CIMMap",
            "name": "Zoning Review",
            "uRI": "CIMPATH=map/map.xml",
            "layers": ["CIMPATH=map/parcels.json"],
            "standaloneTables": ["CIMPATH=map/owners.json"],
        },
        "layerDefinitions": [{
            "type": "CIMFeatureLayer",
            "name": "Parcels",
            "uRI": "CIMPATH=map/parcels.json",
            "featureTable": {
                "type": "CIMFeatureTable",
                "dataConnection": {
                    "type": "CIMStandardDataConnection",
                    "workspaceConnectionString": FIXTURE_GDB,
                    "workspaceFactory": "FileGDB",
                    "dataset": "Parcels",
                    "datasetType": "esriDTFeatureClass",
                },
            },
        }],
        "standaloneTableDefinitions": [{
            "type": "CIMStandaloneTable",
            "name": "Owner Lookup",
            "uRI": "CIMPATH=map/owners.json",
            "dataConnection": {
                "type": "CIMStandardDataConnection",
                "workspaceConnectionString": FIXTURE_SDE_REAL,
                "dataset": "GIS.Owners",
                "datasetType": "esriDTTable",
            },
        }],
        "binaryReferences": [],
    })


def _fixture_pagx():
    """A .pagx: a layout document, whose maps are an array beside the layout."""
    return json.dumps({
        "type": "CIMLayoutDocument",
        "version": "3.5.0",
        "layoutDefinition": {
            "type": "CIMLayout",
            "name": "Zoning Board",
            "uRI": "CIMPATH=layout/layout.xml",
            "elements": [{
                "type": "CIMMapFrame",
                "name": "Map Frame",
                "view": {"type": "CIMMapView",
                         "map": {"uRI": "CIMPATH=map/map.xml"}},
            }],
        },
        "mapDefinitions": [{
            "type": "CIMMap",
            "name": "Inset",
            "uRI": "CIMPATH=map/map.xml",
            "layers": ["CIMPATH=map/roads.json"],
        }],
        "layerDefinitions": [{
            "type": "CIMFeatureLayer",
            "name": "Roads",
            "uRI": "CIMPATH=map/roads.json",
            "featureTable": {
                "type": "CIMFeatureTable",
                "dataConnection": {
                    "type": "CIMStandardDataConnection",
                    "workspaceConnectionString": FIXTURE_SDE_REAL,
                    "dataset": "GIS.Roads",
                    "datasetType": "esriDTFeatureClass",
                },
            },
        }],
        "binaryReferences": [],
    })


def _fixture_std(workspace, dataset):
    return {"type": "CIMStandardDataConnection",
            "workspaceConnectionString": workspace,
            "workspaceFactory": "FileGDB", "dataset": dataset,
            "datasetType": "esriDTTable"}


def _fixture_layers_lyrx(layers):
    """A .lyrx holding several layers, each given as (name, connection)."""
    definitions = []
    for index, (name, connection) in enumerate(layers):
        definitions.append({
            "type": "CIMFeatureLayer", "name": name,
            "uri": "CIMPATH=l%d.json" % index,
            "featureTable": {"type": "CIMFeatureTable",
                             "dataConnection": connection}})
    return json.dumps({
        "type": "CIMLayerDocument",
        "layers": [d["uri"] for d in definitions],
        "layerDefinitions": definitions})


FIXTURE_SQL = ("SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;"
               "DBCLIENT=sqlserver;DATABASE=warehouse1;USER=viewer;"
               "PASSWORD=hunter2")


def _fixture_fd(workspace, dataset, feature_dataset):
    """A layer in a feature dataset, as the CIM spec shapes the connection."""
    return {"type": "CIMFeatureDatasetDataConnection",
            "workspaceConnectionString": workspace,
            "workspaceFactory": "SDE", "dataset": dataset,
            "featureDataset": feature_dataset,
            "datasetType": "esriDTFeatureClass"}


def _fixture_join(destination):
    """A joined layer: a RelQuery wrapper with its two tables nested inside."""
    return {"type": "CIMRelQueryTableDataConnection",
            "sourceTable": _fixture_std(FIXTURE_GDB, "Parcels"),
            "destinationTable": _fixture_std(destination, "GIS.Owners"),
            "primaryKey": "PIN", "foreignKey": "PIN"}


class _Tally(object):
    """The self-test's check()/raises() harness and its footer.

    A class and not closures, so the failing paths can be run on purpose: a
    harness that has never been seen to report a failure is a control that
    cannot fail, and a green run would look the same either way.
    """

    def __init__(self):
        self.passed = 0
        self.failed = []

    def check(self, cond, label):
        if cond:
            self.passed += 1
            print("PASS  %s" % label)
        else:
            self.failed.append(label)
            print("FAIL  %s" % label)

    def raises(self, fn, label):
        try:
            fn()
        except ValueError:
            self.check(True, label)
        except Exception as exc:
            self.check(False, "%s (wrong exception %r)" % (label, exc))
        else:
            self.check(False, "%s (no error raised)" % label)

    def finish(self):
        print("-" * 68)
        total = self.passed + len(self.failed)
        if self.failed:
            print("%d assertions, %d failed" % (total, len(self.failed)))
            for label in self.failed:
                print("  FAILED: %s" % label)
            return 1
        print("%d assertions, 0 failed" % total)
        return 0


def self_test():
    """Assertions over the parser and the decision core. No arcpy, no network."""
    import io
    import shutil
    import subprocess
    import tempfile

    tally = _Tally()
    check, raises = tally.check, tally.raises

    def capture(argv):
        """main() with each stream captured: (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        saved = (sys.stdout, sys.stderr)
        sys.stdout, sys.stderr = out, err
        try:
            code = main(argv)
        finally:
            sys.stdout, sys.stderr = saved
        return code, out.getvalue(), err.getvalue()

    def run(argv):
        """main() with both streams captured, returning (exit code, output)."""
        code, out, err = capture(argv)
        return code, out + err

    print("cimscan self-test: no arcpy, no licence, no network")
    print("-" * 68)

    workdir = tempfile.mkdtemp(prefix="cimscan-test-")
    try:
        home = os.path.join(workdir, "p20")
        os.makedirs(home)
        aprx = _build_fixture_aprx(os.path.join(home, "Planning.aprx"))

        # ---- secret redaction, the security rule
        check("hunter2" not in redact(FIXTURE_SDE),
              "a stored password never survives redaction")
        check(REDACTION in redact(FIXTURE_SDE),
              "the redaction marker takes its place")
        check("SERVER=dbhost1" in redact(FIXTURE_SDE),
              "the server name is kept, it is the whole point of the scan")
        check("USER=viewer" in redact(FIXTURE_SDE), "the user name is kept")
        check(REDACTION in redact("ENCRYPTED_PASSWORD=abc123"),
              "an encrypted_password key is redacted too, the match is on a substring")
        check(redact("DATABASE=x.gdb") == "DATABASE=x.gdb",
              "a connection string with no secret passes through unchanged")
        check(redact("") == "", "an empty workspace redacts to empty")
        check(redact("C:\\data\\parcels.gdb") == "C:\\data\\parcels.gdb",
              "a bare path holds no properties and is left alone")
        portal = redact("URL=https://portal/sharing;TOKEN=abc123;USER=viewer")
        check("abc123" not in portal,
              "a stored portal TOKEN never survives redaction  <-- pinned defect")
        check("USER=viewer" in portal, "and the rest of that connection is kept")
        service = redact("https://host/rest/services/x/FeatureServer"
                         "?token=SECRET123&f=json")
        check("SECRET123" not in service,
              "a token in a service URL query string is redacted too  "
              "<-- pinned defect")
        check(service.endswith("&f=json"),
              "the other query parameters survive, only the value goes")
        check(REDACTION in redact("DATABASE=x;CLIENT_SECRET=shhh"),
              "a client_secret key is redacted, OAuth stores a credential there")
        check(redact("SERVER=a;INSTANCE=b") == "SERVER=a;INSTANCE=b",
              "a connection with no secret is returned byte for byte")

        # ---- a whole .sde property set, the shape Pro really saves
        real = redact(FIXTURE_SDE_REAL)
        check("00022e68" not in real,
              "neither stored password blob survives a real .sde connection")
        check(real.count(REDACTION) == 2,
              "encrypted_password and encrypted_password_utf8 both go")
        check("INSTANCE=sde:sqlserver:dbhost1\\SQLEXPRESS" in real,
              "the instance, which is what a decommissioning plan needs, stays")
        check("USER=viewer_acct" in real and "VERSION=sde.DEFAULT" in real,
              "the user and the version survive redaction")
        real_props = parse_properties(FIXTURE_SDE_REAL)
        check(real_props["INSTANCE"] == "sde:sqlserver:dbhost1\\SQLEXPRESS",
              "a named instance keeps the backslash and the instance name")
        check(real_props["AUTHENTICATION_MODE"] == "DBMS",
              "the authentication mode is read from the same property set")
        check(len(real_props) == 11,
              "every property of the real connection string is parsed")
        check(workspace_path(FIXTURE_SDE_REAL) is None,
              "a real .sde DATABASE is a database on a server, not a folder")

        # ---- connection string properties
        props = parse_properties(FIXTURE_SDE)
        check(props["SERVER"] == "dbhost1", "the server property is read")
        check(props["DATABASE"] == "warehouse1", "the database property is read")
        check(parse_properties("") == {}, "an empty string yields no properties")

        # ---- which workspaces are paths at all
        check(workspace_path(FIXTURE_GDB) == "..\\commondata\\parcels.gdb",
              "a file geodatabase workspace is a path")
        check(workspace_path(FIXTURE_SDE) is None,
              "a remote DATABASE is a database name, not a path")
        check(workspace_path("INSTANCE=sde:oracle11g:gisdb;DATABASE=warehouse1;"
                             "USER=viewer") is None,
              "a direct connect names an INSTANCE and no SERVER, and its "
              "DATABASE is still not a folder")
        for marker in ("DBCLIENT=sqlserver", "DB_CONNECTION_PROPERTIES=dbhost1"):
            check(workspace_path("%s;DATABASE=warehouse1" % marker) is None,
                  "%s with no SERVER or INSTANCE is still a remote database  "
                  "<-- pinned defect" % marker.split("=")[0].lower())
        check(workspace_path("https://services.arcgis.com/x/FeatureServer/0")
              is None, "a service url is not a path")
        check(workspace_path("C:\\gis\\parcels.gdb") == "C:\\gis\\parcels.gdb",
              "a bare path workspace is the path")
        check(workspace_path("") is None, "an empty workspace has no path")
        check(workspace_path("   ") is None,
              "a whitespace-only workspace is not a path either")

        # ---- resolving against the project home, and presence
        relative = "..%scommondata%sx.gdb" % (os.sep, os.sep)
        check(resolve(relative, home) == os.path.normpath(
            os.path.join(workdir, "commondata", "x.gdb")),
              "a relative path resolves against the project home")
        check(resolve(None, home) is None, "no path resolves to nothing")
        check(check_presence(None, False) is None,
              "a connection with no path is unknown, not missing")
        check(check_presence(os.path.join(workdir, "nope.gdb"), False) is False,
              "a resolved path that is not there is missing")
        check(check_presence(home, False) is True,
              "a path that is there is present")
        check(check_presence("\\\\deadserver\\gis\\x.gdb", False,
                             windows=True) is None,
              "a UNC path is left unchecked by default, a dead server hangs the stat")
        check(check_presence("\\\\deadserver\\gis\\x.gdb", True,
                             exists=lambda p: False, windows=True) is False,
              "--check-network turns the UNC stat on")
        check(resolve("C:\\gis\\x.gdb", home) == "C:\\gis\\x.gdb",
              "an absolute workspace path ignores the project home")
        check(resolve("C:\\gis\\..\\gis\\x.gdb", home) == "C:\\gis\\x.gdb",
              "a windows absolute path normalises in windows form on any host"
              "  <-- pinned defect")
        check(resolve("C:/gis/x.gdb", home) == "C:\\gis\\x.gdb",
              "a forward-slash drive path is still windows absolute")
        check(is_windows_absolute("C:\\gis") is True,
              "a drive letter is windows absolute")
        check(is_windows_absolute("\\\\srv\\share") is True,
              "a UNC path is windows absolute")
        check(is_windows_absolute("..\\commondata\\x.gdb") is False,
              "a relative path is not windows absolute")
        check(is_windows_absolute("C:") is False,
              "a bare drive letter with no separator is not a path")
        check(is_windows_absolute("") is False,
              "an empty path is not windows absolute")
        check(is_network_path("\\\\fileserver\\projects\\x.gdb") is True,
              "a UNC path is a network path")
        check(is_network_path("C:\\gis\\x.gdb") is False,
              "a local drive path is not")
        check(is_network_path("") is False,
              "and an empty path is not one either")
        check(is_network_path("//fileserver/projects/x.gdb") is True,
              "a UNC path written with forward slashes is one too")
        check(resolve("C:parcels.gdb", home) == "C:parcels.gdb",
              "a drive-relative workspace is not joined onto the project home")
        check(resolve("C:parcels.gdb", "/srv/proj") == "C:parcels.gdb",
              "and it is left alone on a posix host too  <-- pinned defect")
        check(resolve("/srv/x.gdb", home, isabs=lambda p: True)
              == os.path.normpath("/srv/x.gdb"),
              "a path the host calls absolute ignores the project home, "
              "decided here with isabs injected so Windows takes the branch")

        # ---- THE PINNED DEFECT: two serialisations of one object model
        xml_node = parse_cim(_fixture_layer_xml("L", "Parcels", "DATABASE=x.gdb"))
        json_node = parse_cim(_fixture_lyrx("Events_2005_2018", "", "FATALITIES"))
        check(xml_node["type"] == "CIMFeatureLayer",
              "an .aprx part is CIM XML and parses  <-- pinned defect")
        check(json_node["type"] == "CIMLayerDocument",
              "a .lyrx is bare CIM JSON and parses  <-- pinned defect")
        check(find_connection(xml_node)["dataset"] == "Parcels",
              "the XML spelling DataConnection is found")
        check(find_connection(json_node["layerdefinitions"][0])["dataset"]
              == "Events_2005_2018",
              "the JSON spelling dataConnection is found by the same code")
        check(parse_cim('<A xsi:type="typens:ArrayOfString" '
                        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"/>')
              == [], "an empty ArrayOfString becomes a list, not an empty string")
        raises(lambda: parse_cim(b""),
               "an empty part raises rather than parsing to nothing")
        repeated = parse_cim(
            '<CustomProperties %s><Key>a</Key><Key>b</Key><Key>c</Key>'
            '</CustomProperties>' % FIXTURE_NS)
        check(repeated["key"] == ["a", "b", "c"],
              "repeated sibling tags with no ArrayOf wrapper read as one list")
        check("type" not in repeated,
              "an element with no xsi:type carries no type member")
        check(find_connection("CIMPATH=map/map.xml") is None,
              "a reference string holds no connection")
        stepped = {"extent": {"type": "CIMExtent", "xmin": "0"},
                   "featuretable": {"type": "CIMFeatureTable",
                                    "dataconnection": {
                                        "type": "CIMStandardDataConnection",
                                        "dataset": "Roads"}}}
        check(find_connection(stepped)["dataset"] == "Roads",
              "a member with no connection under it is stepped over, not "
              "mistaken for one")
        # The child is a bare object, not an array of one. CIM writes a
        # one-element array that way often enough that as_list exists for it,
        # and it is the shape that reaches find_connection as a dict it would
        # happily descend into if the key were not skipped.
        inline_group = parse_cim(json.dumps({
            "type": "CIMGroupLayer", "name": "Utilities",
            "layers": {"type": "CIMFeatureLayer", "name": "Mains",
                       "featureTable": {"dataConnection": {
                           "type": "CIMStandardDataConnection",
                           "workspaceConnectionString": FIXTURE_GDB,
                           "dataset": "Mains"}}}}))
        check([s.layer for s in collect_sources(
            "Group.lyrx", {DOCUMENT_ROOT: inline_group}, [DOCUMENT_ROOT],
            home, False)] == ["Mains"],
              "a group layer is not credited with the source of the child "
              "layer written inline underneath it")
        check(part_key({"a.xml": 1}, None) is None,
              "a layer with no uri at all resolves to no part")
        check(as_list("CIMPATH=x") == ["CIMPATH=x"],
              "a one-element array written as a bare value reads as a list")
        check(as_list(None) == [], "and a member that is absent reads as empty")

        # ---- THE PINNED DEFECT: zip entries differing only by case
        parts = {"Map/a.xml": 1, "map/map.xml": 2}
        check(part_key(parts, "CIMPATH=Map/a.xml") == "Map/a.xml",
              "an exact CIMPATH match wins")
        check(part_key(parts, "CIMPATH=MAP/A.XML") == "Map/a.xml",
              "a case-colliding CIMPATH still resolves  <-- pinned defect")
        check(part_key(parts, "0|0|CIMPATH=map/map.xml") == "map/map.xml",
              "a view-prefixed CIMPATH resolves")
        check(part_key(parts, "CIMPATH=Map/gone.xml") is None,
              "a CIMPATH with no part behind it resolves to nothing")

        # ---- THE PINNED DEFECT: a query layer carries no Dataset
        query_connection = {"type": "CIMSqlQueryDataConnection",
                            "workspaceconnectionstring": FIXTURE_SDE,
                            "queryname": "PermitsThisYear"}
        kind, _workspace, dataset, _type = connection_facts(query_connection)
        check(kind == "CIMSqlQueryDataConnection",
              "a query connection with no Dataset does not raise  <-- pinned defect")
        check(dataset == "PermitsThisYear",
              "the query name stands in for the missing dataset")
        check(connection_facts({})[0] == "unknown",
              "an empty connection reads as unknown")
        check(connection_facts(None)[0] == "unknown",
              "a null connection reads as unknown")
        check(connection_facts({"type": "T", "uri": "u1"})[1] == "u1",
              "a connection with only a uri has that uri as its workspace")
        only_url = connection_facts({"type": "T", "url": "h1",
                                     "objectname": "o1", "objecttype": "x1"})
        check(only_url[1:] == ("h1", "o1", "x1"),
              "a service connection reads url, objectName and objectType")
        check(connection_facts({"type": "T", "datasettype": "d1"})[3] == "d1",
              "datasetType is the dataset type when it is present")
        check(connection_facts({"type": "T"})[3] == "T",
              "a connection with no dataset type falls back to its kind")

        # ---- the real zip: nesting, standalone tables, attribution
        document = scan_document(aprx)
        by_layer = dict((s.layer, s) for s in document.sources)
        check(document.status == OK, "a well formed .aprx scans OK")
        check("Buried Parcels" in by_layer,
              "a layer three group layers deep is still found")
        check(by_layer["Buried Parcels"].container == "Planning",
              "the buried layer is attributed to the map that holds it")
        check("Owner Lookup" in by_layer, "a CIMStandaloneTable is found")
        check(by_layer["Owner Lookup"].dataset == "Owners",
              "the standalone table reports its dataset")
        check("Permits Query" in by_layer,
              "the query layer survives the scan of a whole project")
        check(len(document.sources) == 7,
              "all seven sources are reported, none lost to the case collision")
        check(repr(document) == "Document(%s, OK, 7 source(s))" % aprx,
              "a document prints its path, its status and its source count")
        check(repr(by_layer["Owner Lookup"])
              == "Source(Planning/Owner Lookup -> Owners)",
              "a source prints the map, the layer and the dataset")

        # ---- an .aprx in the layout Pro 3.6 writes: JSON parts, not XML
        json_path = _build_fixture_aprx_json(
            os.path.join(home, "Transport.aprx"))
        json_aprx = scan_document(json_path)
        os.remove(json_path)
        check(json_aprx.status == OK and len(json_aprx.sources) == 1,
              "an .aprx of JSON parts scans OK and finds its layer")
        check(json_aprx.sources[0].dataset == "GIS.Roads"
              and json_aprx.sources[0].container == "Transport",
              "the JSON-part layer reports its dataset and its map")
        check("hunter2" not in chr(10).join(report_lines([json_aprx])),
              "a JSON-part .aprx never prints the password either")

        # ---- the relative database path that is not there
        buried = by_layer["Buried Parcels"]
        check(buried.path == os.path.normpath(
            os.path.join(workdir, "commondata", "parcels.gdb")),
              "the relative database path resolved against the project home")
        check(buried.present is False, "and the resolved path is reported missing")
        check(buried.state == MISSING, "its state reads MISSING")

        # ---- redaction reaches every output mode
        check("hunter2" not in json.dumps(document.to_dict()),
              "no password reaches the --json output")
        check("hunter2" not in "\n".join(report_lines([document])),
              "no password reaches the text report")
        check("hunter2" not in json.dumps(group_by_workspace(document.sources)),
              "no password reaches the workspace grouping")

        # ---- workspace grouping, the plan rows
        groups = group_by_workspace(document.sources)
        check(len(groups) == 2, "seven sources collapse onto two workspaces")
        sde_group = [g for g in groups if "dbhost1" in g["workspace"]][0]
        check(sde_group["count"] == 5,
              "four zoning layers and one query layer share a single .sde row")
        check(sde_group["state"] == UNKNOWN,
              "a remote workspace carries no presence verdict")
        check(len([g for g in groups if g["state"] == MISSING]) == 1,
              "the missing file geodatabase is one plan row, not two")

        # ---- a layer reachable twice is still one source
        shared = json.dumps({
            "type": "CIMLayerDocument",
            "layers": ["CIMPATH=g1"],
            "layerDefinitions": [
                {"type": "CIMGroupLayer", "name": "G1", "uri": "CIMPATH=g1",
                 "layers": ["CIMPATH=shared"]},
                {"type": "CIMFeatureLayer", "name": "Shared",
                 "uri": "CIMPATH=shared",
                 "featureTable": {"dataConnection": {
                     "type": "CIMStandardDataConnection",
                     "workspaceConnectionString": "DATABASE=x.gdb",
                     "dataset": "Shared"}}},
                {"type": "CIMGroupLayer", "name": "Orphan", "uri": "CIMPATH=g2",
                 "layers": ["CIMPATH=shared"]}]})
        shared_parts, shared_roots = document_parts(parse_cim(shared))
        twice = collect_sources("shared.lyrx", shared_parts, shared_roots, home,
                                False)
        check([s.layer for s in twice] == ["Shared"],
              "a layer a map and an unreferenced group both hold is reported "
              "once  <-- pinned defect")

        # ---- the shapes a CIM document can take that a .lyrx does not
        check(document_parts([1, 2]) == ({}, []),
              "a json document that is not an object holds no parts")
        bare_root = parse_cim(json.dumps({
            "type": "CIMFeatureLayer", "name": "Solo",
            "featureTable": {"dataConnection": {
                "type": "CIMStandardDataConnection",
                "workspaceConnectionString": "DATABASE=solo.gdb",
                "dataset": "Solo"}}}))
        bare_parts, bare_roots = document_parts(bare_root)
        check(bare_roots == [DOCUMENT_ROOT],
              "a document with no definitions array is its own single part")
        check([s.dataset for s in collect_sources(
            "Bare.lyrx", bare_parts, bare_roots, home, False)] == ["Solo"],
              "the layer such a document holds at its root is still reported  "
              "<-- pinned defect")
        mixed, _mixed_roots = document_parts(parse_cim(json.dumps({
            "layerDefinitions": ["CIMPATH=dangling",
                                 {"type": "CIMFeatureLayer", "name": "Real"}]})))
        check(len(mixed) == 1,
              "a definitions entry that is a reference and not an object is "
              "skipped")

        # ---- the nesting cap, and children that are not layers
        capped = {"type": "CIMGroupLayer", "name": "G0"}
        node = capped
        for depth in range(MAX_NESTING_DEPTH + 4):
            child = {"type": "CIMGroupLayer", "name": "G%d" % (depth + 1)}
            node["layers"] = [child]
            node = child
        nested, _seen = walk_layers({DOCUMENT_ROOT: capped}, [DOCUMENT_ROOT])
        check(len(nested) == MAX_NESTING_DEPTH + 1,
              "inline nesting deeper than the cap is not followed")
        # The cap itself is a tuning knob, so the assertion that matters is the
        # one below it: a depth a person could really build must never be cut
        # short. Sixty is a literal on purpose. Reading it off the constant
        # would make the assertion move whenever the constant moved.
        shallow = {"type": "CIMGroupLayer", "name": "S0"}
        node = shallow
        for depth in range(59):
            child = {"type": "CIMFeatureLayer", "name": "S%d" % (depth + 1)}
            node["layers"] = [child]
            node = child
        deep_enough, _deep_seen = walk_layers({DOCUMENT_ROOT: shallow},
                                              [DOCUMENT_ROOT])
        check(len(deep_enough) == 60,
              "a sixty-deep chain is walked to its end, the cap never "
              "truncates a project a person could build")
        odd = parse_cim(json.dumps({
            "type": "CIMMap", "name": "M", "layers": [
                42,
                {"type": "CIMFeatureLayer", "name": {"value": "not text"},
                 "featureTable": {"dataConnection": {
                     "type": "CIMStandardDataConnection", "dataset": "D"}}}]}))
        odd_layers, _seen = walk_layers({DOCUMENT_ROOT: odd}, [DOCUMENT_ROOT])
        check(len(odd_layers) == 1,
              "a child layer that is not an object at all is skipped")
        check(odd_layers[0][1] == "(unnamed)",
              "a layer name that is not text reads as unnamed, it does not raise")

        # ---- the five fields a .lyrx review is about
        multi = parse_cim(json.dumps({
            "type": "CIMFeatureLayer", "name": "Zoning",
            "renderer": {"type": "CIMUniqueValueRenderer",
                         "fields": ["ZONE", "CLASS"]}}))
        signature = layer_signature(multi)
        check(signature["rendererField"] == "ZONE, CLASS",
              "a unique value renderer reports every field it breaks on")
        check(signature["definitionQuery"] == "",
              "a layer with no feature table has no definition query")
        check(layer_signature({})["connection"] == "unknown",
              "a layer with no connection signs as unknown rather than raising")

        # ---- a repoint of the feature dataset name alone is a change
        def fd_layer(container):
            return {"type": "CIMFeatureLayer", "name": "Hydrants",
                    "featureTable": {"dataConnection": {
                        "type": "CIMFeatureDatasetDataConnection",
                        "workspaceConnectionString": "DATABASE=wh1",
                        "dataset": "wh1.dbo.A",
                        "featureDataset": container}}}
        fd_changes = diff_documents(
            parse_cim(json.dumps(fd_layer("wh1.dbo.FD_old"))),
            parse_cim(json.dumps(fd_layer("wh1.dbo.FD_new"))))
        check(fd_changes == [("feature dataset changed", "Hydrants",
                              "wh1.dbo.FD_old", "wh1.dbo.FD_new")],
              "a layer whose only change is its feature dataset is reported"
              "  <-- pinned defect")
        check(not diff_documents(
            parse_cim(json.dumps(fd_layer("wh1.dbo.FD_old"))),
            parse_cim(json.dumps(fd_layer("wh1.dbo.FD_old")))),
              "and the same feature dataset on both sides is no change")

        # ---- one workspace string, two projects, two plan rows
        gone = os.path.join(workdir, "p2", "common", "x.gdb")
        same_string = [
            Source("p1.aprx", "Map", "L1", "k", "X", "t",
                   "DATABASE=..\\common\\x.gdb",
                   os.path.join(workdir, "p1", "common", "x.gdb"), True),
            Source("p2.aprx", "Map", "L2", "k", "X", "t",
                   "DATABASE=..\\common\\x.gdb", gone, False)]
        rows = group_by_workspace(same_string)
        check(len(rows) == 2,
              "one relative workspace string in two projects is two plan rows  "
              "<-- pinned defect")
        check(sorted(r["state"] for r in rows) == [MISSING, PRESENT],
              "the project whose geodatabase is gone keeps its own MISSING verdict")
        check(any(gone in line for line in
                  report_lines([Document("d", OK, same_string, [])])),
              "the plan row names the resolved path that tells the two apart")

        # ---- filtering
        check(matches_filter(buried, "parcels"), "--filter matches a dataset name")
        check(matches_filter(by_layer["Zoning A"], "sde:sqlserver:dbhost1"),
              "--filter matches a server inside the connection string")
        check(not matches_filter(buried, "oracle"), "--filter rejects a miss")
        check(matches_filter(buried, None), "no --filter matches everything")

        # ---- THE REFUSAL: an unreadable document is never a clean one
        broken = os.path.join(home, "Broken.aprx")
        archive = zipfile.ZipFile(broken, "w")
        archive.writestr("map/map.xml", "<CIMMap><Name>truncated")
        archive.close()
        result = scan_document(broken)
        check(result.status == UNSUPPORTED,
              "a zip whose parts do not parse is UNSUPPORTED, not clean  <-- pinned defect")
        check(result.sources == [], "and it claims no sources of its own")
        check(any("did not parse" in n for n in result.notes),
              "the note names the part that failed")
        check("UNSUPPORTED" in "\n".join(report_lines([result])),
              "the report prints the UNSUPPORTED status")

        empty = os.path.join(home, "Empty.aprx")
        archive = zipfile.ZipFile(empty, "w")
        archive.writestr("readme.txt", "not a project")
        archive.close()
        check(scan_document(empty).status == UNSUPPORTED,
              "a zip with no CIM parts is UNSUPPORTED, not an empty clean project")

        notcim = os.path.join(home, "Notes.lyrx")
        handle = open(notcim, "w")
        handle.write("this is not CIM at all")
        handle.close()
        check(scan_document(notcim).status == UNSUPPORTED,
              "a .lyrx that is not JSON is UNSUPPORTED")
        check(scan_document(os.path.join(home, "gone.aprx")).status == UNSUPPORTED,
              "a document that cannot be opened at all is UNSUPPORTED")

        zero = os.path.join(home, "Zero.lyrx")
        handle = open(zero, "wb")
        handle.close()
        zero_doc = scan_document(zero)
        check(zero_doc.status == UNSUPPORTED,
              "a zero-byte document is UNSUPPORTED, not a project with no layers")
        check(any("empty CIM part" in n for n in zero_doc.notes),
              "and the note says the part was empty")

        settings = os.path.join(home, "Settings.lyrx")
        handle = open(settings, "w")
        handle.write('{"theme": "dark", "recent": ["a.aprx"]}')
        handle.close()
        settings_doc = scan_document(settings)
        check(settings_doc.status == UNSUPPORTED,
              "a .lyrx that is valid json but names no CIM type is UNSUPPORTED  "
              "<-- pinned defect")
        check(settings_doc.sources == [],
              "and it reports no sources, which is why it must not read OK")
        check(any("not a CIM document" in n for n in settings_doc.notes),
              "the note says the root object is not a CIM document")
        lying = os.path.join(home, "Zipped.lyrx")
        archive = zipfile.ZipFile(lying, "w")
        archive.writestr("thumbnail.png", "not CIM either")
        archive.close()
        check(scan_document(lying).status == UNSUPPORTED,
              "a .lyrx that is really a zip with no CIM parts is UNSUPPORTED")
        lying_json = os.path.join(home, "Actually.aprx")
        handle = open(lying_json, "w")
        handle.write(_fixture_lyrx("Roads", "", "SPEED"))
        handle.close()
        lying_doc = scan_document(lying_json)
        check(lying_doc.status == OK and lying_doc.sources[0].dataset == "Roads",
              "an .aprx that is really CIM json still scans, the dispatch is on "
              "the bytes and not on the extension")

        # ---- .mapx and .pagx, the two document types with no zip and no array
        mapx = os.path.join(home, "Zoning.mapx")
        handle = open(mapx, "w")
        handle.write(_fixture_mapx())
        handle.close()
        mapx_doc = scan_document(mapx)
        mapx_layers = dict((s.layer, s) for s in mapx_doc.sources)
        check(mapx_doc.status == OK, "a .mapx scans OK")
        check(sorted(mapx_layers) == ["Owner Lookup", "Parcels"],
              "a standalone table the .mapx map holds is reported, not dropped  "
              "<-- pinned defect")
        check(mapx_layers["Parcels"].container == "Zoning Review",
              "the .mapx layer is attributed to the map inside the document  "
              "<-- pinned defect")
        check(mapx_layers["Parcels"].state == MISSING,
              "its relative file geodatabase is resolved and checked like any "
              "other")
        check("00022e68" not in json.dumps(mapx_doc.to_dict()),
              "no stored .sde password reaches the .mapx output")
        check(mapx_layers["Owner Lookup"].dataset == "GIS.Owners",
              "the uRI spelling a real CIM document uses still resolves")

        pagx = os.path.join(home, "Board.pagx")
        handle = open(pagx, "w")
        handle.write(_fixture_pagx())
        handle.close()
        pagx_doc = scan_document(pagx)
        check(pagx_doc.status == OK, "a .pagx scans OK")
        check([s.layer for s in pagx_doc.sources] == ["Roads"],
              "the layer inside the layout's map frame is reported")
        check(pagx_doc.sources[0].container == "Inset",
              "and it is attributed to the map the layout frames")
        check(REDACTION in pagx_doc.sources[0].workspace,
              "the .sde credential in a .pagx is redacted like any other")
        # A layout template holds a layoutDefinition and nothing else. Leaving
        # that member out of the part table sent the whole document through the
        # root sentinel, and the document object itself came back as a layer
        # called "(unnamed)": a row in the report that names nothing at all.
        layout_only = parse_cim(json.dumps({
            "type": "CIMLayoutDocument", "version": "3.5.0",
            "layoutDefinition": {
                "type": "CIMLayout", "name": "Blank Board",
                "uRI": "CIMPATH=layout/layout.xml",
                "elements": [{"type": "CIMMapFrame", "name": "Frame"}]}}))
        only_parts, only_roots = document_parts(layout_only)
        check(only_roots == ["CIMPATH=layout/layout.xml"],
              "a .pagx holding only a layout indexes the layout as its part")
        only_layers, _only_seen = walk_layers(only_parts, only_roots)
        check(only_layers == [],
              "so the document itself is never reported as an unnamed layer  "
              "<-- pinned defect")

        # ---- the --json payload
        payload = json_report([document, result], "dbhost1", root=workdir)
        shown = [s["layer"] for d in payload["documents"] for s in d["sources"]]
        check(len(shown) == 5,
              "--json is filtered like the text report, not left unfiltered")
        check("Buried Parcels" not in shown,
              "a source the filter rejected is absent from the json documents")
        check("hunter2" not in json.dumps(payload),
              "no password reaches the json payload")
        check([d["status"] for d in payload["documents"]].count(UNSUPPORTED) == 1,
              "the json payload still carries the UNSUPPORTED document")
        check(payload["workspaces"][0]["count"] == 5,
              "the json workspace rows are filtered too")

        # ---- a layer name the console codepage cannot encode
        wide = os.path.join(home, "Wide.aprx")
        archive = zipfile.ZipFile(wide, "w")
        archive.writestr(
            "map/map.xml",
            '<CIMMap xsi:type="typens:CIMMap" %s><Name>Mapa</Name>'
            '<Layers xsi:type="typens:ArrayOfString">'
            '<String>CIMPATH=Map/w.xml</String></Layers></CIMMap>' % FIXTURE_NS)
        archive.writestr("Map/w.xml", _fixture_layer_xml(
            u"\u5730\u7c4d\u56fe\u5c42", "Parcels", FIXTURE_GDB))
        archive.close()
        narrow = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        saved_stdout = sys.stdout
        sys.stdout = narrow
        try:
            code = main([wide])
        finally:
            sys.stdout = saved_stdout
        check(code == 0,
              "a layer name the console codepage cannot encode does not kill "
              "the scan  <-- pinned defect")

        # ---- --contents
        def listed_layer(name, table=None, **more):
            return dict({"type": "CIMFeatureLayer", "name": name,
                         "visibility": True, "featureTable": table or {}},
                        **more)

        def saved(name, where):
            return {"type": "CIMDefinitionFilter", "name": name,
                    "definitionExpression": where}

        def text(name, words, **more):
            return dict({"type": "CIMGraphicElement", "name": name,
                         "visible": True, "graphic": {
                             "type": "CIMTextGraphic", "text": words}}, **more)
        sheets = os.path.join(workdir, "sheets")
        os.makedirs(sheets)
        board = os.path.join(sheets, "Contents.pagx")
        with open(board, "w") as handle:
            json.dump({
                "type": "CIMLayoutDocument",
                "layoutDefinition": {
                    "type": "CIMLayout", "name": "Sheet",
                    "uRI": "CIMPATH=layout/a.json", "elements": [
                        text("Title", "Flood zones\n2019 edition"),
                        {"type": "CIMGroupElement", "name": "Box",
                         "visible": False,
                         "elements": [text("Note", "PASSWORD=hunter2")]},
                        {"type": "CIMMapFrame", "visible": True}, "junk"]},
                "mapDefinitions": [{
                    "type": "CIMMap", "name": "Main",
                    "uRI": "CIMPATH=map/a.json",
                    "layers": ["CIMPATH=map/g.json", "CIMPATH=map/q.json"],
                    "standaloneTables": ["CIMPATH=map/t.json"]}],
                "layerDefinitions": [
                    {"type": "CIMGroupLayer", "name": "Old",
                     "uRI": "CIMPATH=map/g.json", "visibility": False,
                     "layers": ["CIMPATH=map/r.json"]},
                    listed_layer("Roads", {
                        "definitionExpression": "CLASS = 1",
                        "definitionExpressionName": "Main roads",
                        "definitionFilterChoices": [
                            saved("Main roads", "CLASS = 1"),
                            saved("Lanes", "CLASS = 9"), "junk"]},
                                 uRI="CIMPATH=map/r.json"),
                    listed_layer("Permits", {"dataConnection": {
                        "type": "CIMSqlQueryDataConnection",
                        "workspaceConnectionString": FIXTURE_SDE,
                        "sqlQuery": "select * from permits"}},
                                 uRI="CIMPATH=map/q.json")],
                "standaloneTableDefinitions": [
                    {"type": "CIMStandaloneTable", "name": "Owners",
                     "uRI": "CIMPATH=map/t.json",
                     "definitionExpression": "ACTIVE = 'Y'"}]}, handle)
        rows = [(r["kind"], r["path"], r["hidden"], r["text"])
                for r in scan_document(board).contents]
        by_group = "hidden by a group"
        check(rows == [
            ("layout", "Sheet", "", ""),
            ("text", "Sheet > Title", "", "Flood zones 2019 edition"),
            ("text", "Sheet > Box > Note", "hidden",
             "PASSWORD=" + REDACTION),
            ("map frame", "Sheet > (unnamed)", "", ""),
            ("map", "Main", "", ""),
            ("layer", "Main > Old", "hidden", ""),
            ("layer", "Main > Old > Roads", by_group, ""),
            ("query", "Main > Old > Roads", by_group, "CLASS = 1"),
            ("saved query", "Main > Old > Roads > Lanes", by_group,
             "CLASS = 9"),
            ("layer", "Main > Permits", "", ""),
            ("sql", "Main > Permits", "", "select * from permits"),
            ("table", "Main > Owners", "", ""),
            ("query", "Main > Owners", "", "ACTIVE = 'Y'")],
              "contents: every map, layer, query, SQL and layout text is "
              "listed, a layer in a hidden group is not called shown, and a "
              "password is masked  <-- pinned defect")
        check(content_row("layer", "x", hidden_reason(
            {"visibility": "false"}, "visibility"))["hidden"] == "hidden"
              and hidden_reason({}, "visibility") == "",
              "contents: an XML part's false is hidden, and no flag is not")

        def printed(*argv):
            keep, sys.stdout = sys.stdout, io.StringIO()
            try:
                return main([board] + list(argv)), sys.stdout.getvalue()
            finally:
                sys.stdout = keep
        code, shown = printed("--contents")
        check(code == 3 and "   saved query Main > Old > Roads > Lanes  "
              "[hidden by a group]: CLASS = 9\n" in shown
              and "hunter2" not in shown,
              "--contents prints the rows under the document")
        check("CLASS" not in printed()[1] and
              "contents" not in json.loads(printed("--json")[1])[
                  "documents"][0],
              "without --contents neither report changes")
        code, shown = printed("--contents", "--filter", "class = 9")
        check(code == 0 and "Lanes" in shown and "Permits" not in shown,
              "--filter finds a document by a saved query  <-- pinned defect")
        got = json.loads(printed("--contents", "--json", "--filter",
                                 "flood")[1])["documents"][0]["contents"]
        check([r["path"] for r in got] == ["Sheet > Title"],
              "--json carries the filtered rows")

        # ---- the .lyrx path end to end, and the semantic diff
        lyrx = os.path.join(home, "Events.lyrx")
        handle = open(lyrx, "w")
        handle.write(_fixture_lyrx("Events_2005_2018", "YEAR >= 2010", "FATALITIES"))
        handle.close()
        lyrx_doc = scan_document(lyrx)
        check(lyrx_doc.status == OK, "an unzipped .lyrx scans OK")
        check(lyrx_doc.sources[0].dataset == "Events_2005_2018",
              "the .lyrx source is read without any zip involved")

        before = parse_cim(_fixture_lyrx("Events_2005_2018", "YEAR >= 2010",
                                         "FATALITIES"))
        after = parse_cim(_fixture_lyrx("Events_2019_2024", "YEAR >= 2019",
                                        "EVENTS"))
        kinds = [c[0] for c in diff_documents(before, after)]
        check("source repointed" in kinds, "the diff reports a repointed source")
        check("definition query changed" in kinds,
              "the diff reports a changed definition query")
        check("renderer field changed" in kinds,
              "the diff reports a changed renderer field")
        check(len(kinds) == 3, "an unchanged field is not reported")
        check(diff_documents(before, before) == [],
              "a document diffed against itself reports nothing")
        renamed = parse_cim(_fixture_lyrx("Events_2005_2018", "YEAR >= 2010",
                                          "FATALITIES", name="Renamed"))
        kinds = [c[0] for c in diff_documents(before, renamed)]
        check("layer removed" in kinds and "layer added" in kinds,
              "a renamed layer reads as one removed and one added")
        rendered = diff_lines(diff_documents(before, renamed))
        check(rendered[-1] == "2 change(s)",
              "the rendered diff counts the changes it printed")
        check("layer removed: Events" in rendered,
              "the removed layer is named")
        check("   before: Events" in rendered,
              "a removal prints a before side and no after side")
        check("   after:  Renamed" in rendered,
              "an addition prints an after side and no before side")
        check(len(rendered) == 6,
              "neither half of a rename prints an empty side")
        check(diff_lines([])[0].startswith("no semantic difference"),
              "two identical documents render as one line saying so")

        # ---- the command line, end to end
        handle = open(os.path.join(home, "Planning.aprx.bak"), "w")
        handle.write("the backup Pro leaves beside a project")
        handle.close()
        walked = find_documents(home)
        check(not any(p.endswith(".bak") for p in walked),
              "a backup file beside a project is not walked as a document")
        check(len(walked) == 12,
              "the directory walk finds every document in the tree")
        check(sorted(set(os.path.splitext(p)[1] for p in walked))
              == [".aprx", ".lyrx", ".mapx", ".pagx"],
              "all four extensions the README claims are walked")
        # ---- a directory the walk cannot list, against a real ACL
        blocked = os.path.join(workdir, "blocked")
        os.makedirs(os.path.join(blocked, "locked"))
        handle = open(os.path.join(blocked, "locked", "Hidden.lyrx"), "w")
        handle.write(_fixture_lyrx("Roads", "", "SPEED"))
        handle.close()
        undo = _deny_read(os.path.join(blocked, "locked"))
        try:
            denied = []
            check(find_documents(blocked, denied) == [] and len(denied) == 1,
                  "an unreadable subdirectory is counted, not walked past"
                  "  <-- pinned defect")
            code, out = run([blocked])
            check(code == 1,
                  "an unreadable directory reaches exit 1, as UNSUPPORTED does")
            check("1 unreadable directory(s)" in out and "locked" in out,
                  "and the report names the directory it could not list")
            code, out = run([blocked, "--json"])
            check(json.loads(out)["unreadable_directories"]
                  == [os.path.join(blocked, "locked")],
                  "--json names it too, so the two modes cannot disagree")
        finally:
            undo()
        code, out = run([blocked])
        check(code == 0 and "0 unreadable directory(s)" in out,
              "the same tree exits 0 once the folder can be listed again")
        readable = []
        find_documents(home, readable)
        check(readable == [], "a fully readable root reports none unreadable")

        code, out = run([home])
        check(code == 1, "a tree holding an unreadable document exits 1")
        check("Zoning.mapx" in out and "Board.pagx" in out,
              "the report names the .mapx and the .pagx it scanned")
        check("6 OK, 6 UNSUPPORTED" in out,
              "the footer separates the readable documents from the rest")
        code, out = run([home, "--filter", "dbhost1"])
        check("Zoning A" in out, "--filter keeps a layer on the matched server")
        check("Buried Parcels" not in out,
              "--filter drops a layer that does not match")
        check("Events.lyrx" not in out,
              "a document whose every source the filter rejected stays quiet")
        check("Notes.lyrx" in out,
              "an UNSUPPORTED document is printed whatever the filter says")
        hostile = "ok\x1b[2K\rFAKE\u202e\u200b\u2066\ufeff"
        trap = os.path.join(workdir, "hostile")
        os.mkdir(trap)
        handle = open(os.path.join(trap, "H.lyrx"), "w")
        handle.write(_fixture_lyrx("DS" + hostile, None, "F", name=hostile))
        handle.close()
        code, out = run([trap])
        check("ok?[2K?FAKE????" in out
              and not _UNPRINTABLE.search(out.replace("\n", "")),
              "a name with escape, bidi and zero-width characters prints "
              "with each one replaced  <-- pinned defect")
        code, out = run([home, "--json", "--filter", "GIS.Owners"])
        payload = json.loads(out)
        check(payload["root"] == home, "--json names the root it scanned")
        check([s["layer"] for d in payload["documents"] for s in d["sources"]]
              == ["Owner Lookup"],
              "--json --filter reports the one source that matched")
        # The authorisation flags, end to end, against a path that really is
        # stat-ed. "\\\\.\\" is the Win32 device namespace: it is shaped like a
        # UNC path, so it takes the network branch, and the object manager
        # resolves it locally. No server, no share, no SMB timeout. Elsewhere it
        # is an ordinary relative name that is also not there. Either way the
        # stat runs for real and answers False, so the flag moving the verdict
        # from unknown to MISSING is the stat happening and nothing else.
        unc = os.path.join(home, "Unc.lyrx")
        handle = open(unc, "w")
        handle.write(json.dumps({
            "type": "CIMLayerDocument", "version": "3.5.0",
            "layers": ["CIMPATH=unc.json"],
            "layerDefinitions": [{
                "type": "CIMFeatureLayer", "name": "UNC Parcels",
                "uRI": "CIMPATH=unc.json",
                "featureTable": {"type": "CIMFeatureTable", "dataConnection": {
                    "type": "CIMStandardDataConnection",
                    "workspaceConnectionString":
                        "DATABASE=\\\\.\\nosuchshare\\parcels.gdb",
                    "dataset": "Parcels"}}}]}))
        handle.close()
        code, out = run([unc])
        check(code == 3 and UNKNOWN in out and MISSING not in out,
              "a UNC source is unknown while the network check is off")
        # A POSIX host cannot evaluate a Windows path, so there the flag changes
        # nothing and the verdict stays unknown. One assertion, both hosts.
        code, out = run([unc, "--check-network"])
        check(code == (0 if os.name == "nt" else 3)
              and (MISSING in out) == (os.name == "nt"),
              "--check-network stats it for real on Windows, MISSING there")
        code, out = run([unc, "--apply"])
        check(code == (0 if os.name == "nt" else 3)
              and (MISSING in out) == (os.name == "nt"),
              "--apply authorises that same stat, which is all --apply does")
        code, out = run([mapx, "--apply"])
        check(code == 3 and "Owner Lookup" in out,
              "and it scans the document exactly as it would without the flag")
        code, out = run([])
        check(code == 64, "no argument at all is a usage error")
        check("--self-test" in out, "and the message says how to try the tool")
        code, out = run([os.path.join(home, "nowhere")])
        check(code == 2, "a scan path that does not exist exits 2")
        nothing = os.path.join(workdir, "no-documents")
        os.makedirs(nothing)
        code, out = run([nothing])
        check(code == 0 and "no .aprx, .lyrx, .mapx or .pagx" in out,
              "a folder holding no documents exits 0 and says so")

        shouty = os.path.join(workdir, "shouty")
        os.makedirs(shouty)
        handle = open(os.path.join(shouty, "Legacy.LYRX"), "w")
        handle.write(_fixture_lyrx("Roads", "", "SPEED"))
        handle.close()
        check([os.path.basename(p) for p in find_documents(shouty)]
              == ["Legacy.LYRX"],
              "an extension in capitals is still an ArcGIS document")
        code, out = run([shouty])
        check(code == 0 and "Roads" in out,
              "and the walk hands it to the scanner like any other")

        repointed = os.path.join(home, "Events2.lyrx")
        handle = open(repointed, "w")
        handle.write(_fixture_lyrx("Events_2019_2024", "YEAR >= 2019", "EVENTS"))
        handle.close()
        code, out = run(["--diff", lyrx, repointed])
        check(code == 0, "--diff on two readable documents exits 0")
        check("definition query changed: Events" in out and "3 change(s)" in out,
              "--diff prints the three fields that moved")
        code, out = run(["--diff", lyrx, repointed, "--json"])
        check([c["change"] for c in json.loads(out)] ==
              ["source repointed", "definition query changed",
               "renderer field changed"],
              "--diff --json emits the same three changes as data")
        code, out = run(["--diff", lyrx, os.path.join(home, "gone.lyrx")])
        check(code == 2, "--diff against a document that is not there exits 2")
        code, out = run(["--diff", lyrx, notcim])
        check(code == 1, "--diff on a document that will not parse exits 1")
        check(UNSUPPORTED in out, "and it says which document was unreadable")

        # ---- the harness itself reports a failure when it sees one
        probe = _Tally()
        shown = io.StringIO()
        saved_stdout = sys.stdout
        sys.stdout = shown
        try:
            probe.check(False, "deliberate")
            probe.raises(lambda: None, "no error")
            probe.raises(lambda: 1 // 0, "wrong error")
            probe.raises(lambda: int("x"), "right error")
            probe_code = probe.finish()
        finally:
            sys.stdout = saved_stdout
        check(probe_code == 1 and probe.passed == 1 and len(probe.failed) == 3,
              "the harness counts three failures and one pass, and exits 1")
        check("FAIL  deliberate" in shown.getvalue()
              and "(no error raised)" in shown.getvalue()
              and "(wrong exception" in shown.getvalue()
              and "4 assertions, 3 failed" in shown.getvalue()
              and "  FAILED: deliberate" in shown.getvalue(),
              "and it names each failure, so a red run cannot read as green")

        # ---- the file is a program and a module
        import runpy
        loaded = runpy.run_path(os.path.abspath(__file__),
                                run_name="cimscan_import")
        check(callable(loaded["main"]) and loaded["OK"] == OK,
              "loading the file as a module defines main and runs nothing")

        # ---- an .sde on the command line is named, not misread as XML
        check(not_cim_note("prod.sde") is not None
              and "stalehost" in not_cim_note("prod.sde")
              and ".sde" in not_cim_note("prod.sde"),
              "the note names the .sde file type and points at stalehost")
        check(not_cim_note("PROD.SDE") == not_cim_note("prod.sde"),
              "an .sde in capitals is named the same way")
        check(not_cim_note("Zoning.lyrx") is None
              and not_cim_note("noextension") is None
              and not_cim_note("") is None and not_cim_note(None) is None,
              "a CIM document, a bare name and no name get no such note")
        sdedir = os.path.join(workdir, "sdedir")
        os.makedirs(sdedir)
        sde = os.path.join(sdedir, "Prod.sde")
        handle = open(sde, "wb")
        handle.write(b"\x00\x01SERVER=dbhost1;PASSWORD=hunter2\xff")
        handle.close()
        sde_doc = scan_document(sde)
        check(sde_doc.status == UNSUPPORTED and sde_doc.sources == [],
              "an .sde is UNSUPPORTED with no sources, as it was before")
        check(len(sde_doc.notes) == 1 and "stalehost" in sde_doc.notes[0]
              and "invalid token" not in sde_doc.notes[0],
              "its note names stalehost instead of an XML parse error  "
              "<-- pinned defect")
        gone_sde = scan_document(os.path.join(sdedir, "gone.sde"))
        check(gone_sde.notes == sde_doc.notes,
              "a missing .sde gets the same note, so the file is never opened")
        code, out = run([sde])
        check(code == 1 and "[UNSUPPORTED]" in out and "stalehost" in out
              and "invalid token" not in out,
              "the command line names the file type and exits 1 as before")
        check("hunter2" not in out,
              "and no byte of the .sde reaches the report")
        code, out = run([sde, "--json"])
        check(code == 1 and "hunter2" not in out
              and json.loads(out)["documents"][0]["notes"] == sde_doc.notes,
              "--json carries the same note and none of the file")
        check(find_documents(sdedir) == [],
              "a tree walk still does not pick up .sde files")
        code, out = run(["--diff", sde, lyrx])
        check(code == 1 and "stalehost" in out and "Prod.sde" in out,
              "--diff names an .sde given as the first document")
        code, out = run(["--diff", lyrx, sde])
        check(code == 1 and "stalehost" in out,
              "and as the second document")
        code, out = run([sdedir])
        check(code == 0 and "no .aprx, .lyrx, .mapx or .pagx documents" in out
              and "stalehost" not in out,
              "a folder of .sde files exits 0 with the no-documents sentence "
              "(a documented limit)")
        # ---- a package is reported, not walked past
        packages = os.path.join(workdir, "packages")
        os.makedirs(packages)
        for leaf in ("a.mpkx", "b.ppkx", "c.lpkx", "D.SD"):
            open(os.path.join(packages, leaf), "wb").close()
        code, out = run([packages])
        check(code == 1 and all(leaf in out for leaf in
                                ("a.mpkx", "b.ppkx", "c.lpkx", "D.SD"))
              and "4 document(s), 0 OK, 4 UNSUPPORTED" in out,
              "a folder that holds only packages names each one and exits 1, "
              "not a clean 0  <-- pinned defect")
        check(out.count("was not opened") == 4 and "Extract it" in out,
              "the note says that the package was not opened and what to do")
        check(not_cim_note(".sde") is None,
              "a file named exactly .sde is not recognised (a documented limit)")

        # ---- documented limits, pinned so the README cannot drift from them
        check(_lower_keys({"uri": 1, "uRI": 2}) == {"uri": 2},
              "two keys that differ only in case merge, the last one wins")
        utf16 = os.path.join(workdir, "utf16.lyrx")
        with open(utf16, "wb") as handle:
            handle.write(u'{"type": "CIMLayerDocument"}'.encode("utf-16"))
        check(scan_document(utf16).status == UNSUPPORTED,
              "a UTF-16 .lyrx is UNSUPPORTED, not read")
        listconn = os.path.join(workdir, "listconn.lyrx")
        with open(listconn, "w") as handle:
            handle.write(json.dumps({
                "type": "CIMLayerDocument", "layers": ["CIMPATH=l.json"],
                "layerDefinitions": [{
                    "type": "CIMFeatureLayer", "name": "L",
                    "uri": "CIMPATH=l.json",
                    "featureTable": {"dataConnection": [{}]}}]}))
        listed = scan_document(listconn)
        check(listed.status == OK and listed.sources == [],
              "a dataConnection that is an array is skipped (a documented limit)")

        # ---- credentials in the shapes the first pass missed
        amp = redact("USER=a;PASSWORD=Summer&Winter1;SERVER=h")
        check("Winter1" not in amp and amp.endswith(";SERVER=h"),
              "a password holding an ampersand is redacted whole  "
              "<-- pinned defect")
        semi = redact("PASSWORD=ab;cd9;SERVER=h")
        check("cd9" not in semi and semi.endswith(";SERVER=h"),
              "a password holding a semicolon loses its tail too  "
              "<-- pinned defect")
        quoted = redact('PASSWORD="ab;cd=9";SERVER=h')
        check("cd=9" not in quoted and quoted.endswith(";SERVER=h"),
              "a quoted password holding a semicolon is one value  "
              "<-- pinned defect")
        check("cd9" not in redact('PASSWORD="ab;cd9'),
              "an unclosed quote over-redacts instead of leaking")
        apostrophe = redact("DATABASE=C:\\it's;PASSWORD=p;USER=u")
        check(apostrophe == "DATABASE=C:\\it's;PASSWORD=%s;USER=u" % REDACTION,
              "an apostrophe inside a path opens no quote")
        check(redact("PASSWORD=x;") == "PASSWORD=%s;" % REDACTION,
              "an empty chunk after a secret is kept, not swallowed")
        url_key = redact("URL=https://h/x/FeatureServer?token=topsecretA&f=json")
        check("topsecretA" not in url_key and url_key.endswith("&f=json")
              and url_key.startswith("URL=https://h/"),
              "a token in the query of a URL= property is redacted  "
              "<-- pinned defect")
        custom = redact("URL=https://h/x;CUSTOMPARAMETERS=token=topsecretC")
        check("topsecretC" not in custom and custom.startswith("URL=https://h/x;"),
              "a token inside CUSTOMPARAMETERS=token=... is redacted  "
              "<-- pinned defect")
        userinfo = redact("https://svcuser:Hunter9Secret@maps.example.org/x")
        check("Hunter9Secret" not in userinfo and "svcuser" in userinfo
              and userinfo.endswith("@maps.example.org/x"),
              "a password in URL userinfo is redacted, the user kept  "
              "<-- pinned defect")
        check(all(REDACTION in redact(t) for t in
                  ("PWD=a", "DB_PASSWD=a", "X=1;pwd=a")),
              "pwd and passwd spellings are redacted, in any case")
        ftp = "ftp://u:pw@host/x"
        check(workspace_path(ftp) is None and "pw@" not in redact(ftp),
              "a URL of any scheme is no folder, so its userinfo is not "
              "copied into the path  <-- pinned defect")
        check(workspace_path("C:\\data\\x.gdb") == "C:\\data\\x.gdb"
              and workspace_path("//host/share/x.gdb") == "//host/share/x.gdb",
              "a drive path and a UNC path are still paths, not schemes")

        # ---- a joined layer reports the tables it joins
        join_workspace = ("SERVER=olddb;INSTANCE=sde:sqlserver:olddb;"
                          "DATABASE=warehouse1")
        joindir = os.path.join(workdir, "joins")
        os.makedirs(joindir)
        join_path = os.path.join(joindir, "Joined.lyrx")
        handle = open(join_path, "w")
        handle.write(_fixture_layers_lyrx(
            [("Parcels joined", _fixture_join(join_workspace))]))
        handle.close()
        join_doc = scan_document(join_path)
        check(len(join_doc.sources) == 2
              and sorted(s.dataset for s in join_doc.sources)
              == ["GIS.Owners", "Parcels"],
              "a joined layer reports its source and destination tables  "
              "<-- pinned defect")
        check(any("olddb" in s.workspace for s in join_doc.sources),
              "the server behind the join is in the report")
        code, out = run([joindir, "--filter", "olddb"])
        check(code == 3 and "1 source(s)" in out and "GIS.Owners" in out,
              "--filter finds the server hidden behind a join  "
              "<-- pinned defect")
        bare = {"type": "CIMRelQueryTableDataConnection"}
        check(leaf_connections(bare) == [bare] and leaf_connections(None)
              == [None] and leaf_connections(_fixture_std("", "x"))[0]["dataset"]
              == "x", "a connection with nothing nested is its own leaf")
        as_pair = {"type": "CIMRelQueryTableDataConnection",
                   "sourceTable": [_fixture_std("A", "a"), _fixture_std("B", "b")]}
        check([c["dataset"] for c in leaf_connections(as_pair)] == ["a", "b"],
              "a list of nested connections is read as a list")
        join_after = os.path.join(joindir, "JoinedAfter.lyrx")
        handle = open(join_after, "w")
        handle.write(_fixture_layers_lyrx(
            [("Parcels joined", _fixture_join("DATABASE=..\\owners.gdb"))]))
        handle.close()
        code, out = run(["--diff", join_path, join_after])
        check(code == 0 and "source repointed: Parcels joined" in out,
              "--diff sees a repoint of the joined table  <-- pinned defect")

        # ---- --diff keeps two layers of one name apart
        dup_a = os.path.join(joindir, "DupA.lyrx")
        dup_b = os.path.join(joindir, "DupB.lyrx")
        for target, first in ((dup_a, "DATABASE=a.gdb"),
                              (dup_b, "DATABASE=z.gdb")):
            handle = open(target, "w")
            handle.write(_fixture_layers_lyrx([
                ("Roads", _fixture_std(first, "R")),
                ("Roads", _fixture_std("DATABASE=b.gdb", "R"))]))
            handle.close()
        code, out = run(["--diff", dup_a, dup_b])
        check(code == 0 and "source repointed: Roads" in out
              and "1 change(s)" in out and "(#2)" not in out,
              "repointing the first of two same-named layers is reported  "
              "<-- pinned defect")
        code, out = run(["--diff", dup_a, dup_a])
        check(code == 0 and "no semantic difference" in out,
              "the same two same-named layers compare equal")

        # ---- --diff refuses what the scan refuses
        not_cim = []
        for index, body in enumerate(('{"theme": "dark"}', '{}', '[1, 2]')):
            target = os.path.join(joindir, "NotCim%d.lyrx" % index)
            handle = open(target, "w")
            handle.write(body)
            handle.close()
            not_cim.append(target)
        code, out = run(["--diff", not_cim[0], not_cim[1]])
        check(code == 1 and "not a CIM document" in out
              and "no semantic difference" not in out,
              "--diff of two JSON files that are not CIM exits 1  "
              "<-- pinned defect")
        code, out = run(["--diff", join_path, not_cim[2]])
        check(code == 1 and "NotCim2.lyrx" in out,
              "--diff names the second document when only it is not CIM")
        check(is_cim_root({"type": "CIMLayerDocument"})
              and not is_cim_root({}) and not is_cim_root([])
              and not is_cim_root({"type": 5}),
              "only a dict whose type starts with CIM is a CIM root")
        code, out = run(["--diff", dup_a, dup_b, joindir])
        check(code == 64 and "exactly two documents" in out
              and "source repointed" not in out,
              "--diff with a third argument is a usage error  "
              "<-- pinned defect")
        code, out = run(["--diff", joindir, joindir])
        check(code == 64 and "is a folder" in out
              and "no such document" not in out,
              "--diff given two existing folders is a usage error, not a "
              "missing path  <-- pinned defect")

        # ---- --diff does not call a damaged document clean
        stale = []
        for dataset in ("A", "B"):
            target = os.path.join(joindir, "Stale%s.lyrx" % dataset)
            handle = open(target, "w")
            handle.write(json.dumps({
                "type": "CIMLayerDocument", "layers": ["CIMPATH=gone.json"],
                "layerDefinitions": [{
                    "type": "CIMFeatureLayer", "name": "L",
                    "uri": "CIMPATH=l.json",
                    "featureTable": {"dataConnection": {
                        "type": "CIMStandardDataConnection",
                        "workspaceConnectionString": "DATABASE=x.gdb",
                        "dataset": dataset}}}]}))
            handle.close()
            stale.append(target)
        code, out = run(["--diff", stale[0], stale[1]])
        check(code == 1 and "source repointed: L" in out
              and "names no part of the document: CIMPATH=gone.json" in out,
              "--diff sees a repoint behind a stale root list and exits 1  "
              "<-- pinned defect")
        dangling_seen = []
        check(diff_documents({"type": "CIMLayerDocument", "layers": ["CIMPATH=x"]},
                             {"type": "CIMLayerDocument", "layers": []},
                             dangling_seen) == [] and dangling_seen == ["CIMPATH=x"],
              "diff_documents hands back the references that name no part")

        # ---- a Windows path read on a POSIX host is unknown, not MISSING
        gone = lambda _p: False
        mapped = lambda p: p == "C:\\"
        check(check_presence("C:\\data\\x.gdb", False, gone, windows=False)
              is None and check_presence("C:x.gdb", False, gone, windows=False)
              is None,
              "a drive path on a POSIX host is unknown, not MISSING  "
              "<-- pinned defect")
        check(check_presence("\\\\host\\share\\x.gdb", True, gone, windows=False)
              is None,
              "a UNC path on a POSIX host is unknown even with --check-network"
              "  <-- pinned defect")
        check(check_presence("C:\\data\\x.gdb", False, mapped, windows=True)
              is False and check_presence("/srv/x.gdb", False, gone,
                                          windows=False) is False,
              "a Windows host still stats its drive, and a POSIX host its own")
        check(check_presence("X:\\projects\\p.gdb", False, mapped,
                             windows=True) is None,
              "a drive letter the session does not have is unknown, not "
              "MISSING  <-- pinned defect")
        check(check_presence("C:\\data\\x.gdb", False,
                             lambda p: p in ("C:\\", "C:\\data\\x.gdb"),
                             windows=True) is True,
              "a path on a drive the session does have is still present")
        drive_path = os.path.join(joindir, "Drive.lyrx")
        handle = open(drive_path, "w")
        handle.write(_fixture_layers_lyrx(
            [("Drive", _fixture_std("DATABASE=C:\\cimscan-no-such\\x.gdb", "x"))]))
        handle.close()
        check(scan_document(drive_path).sources[0].state
              == (MISSING if os.name == "nt" else UNKNOWN),
              "end to end, the verdict on a drive path depends on the host that "
              "can evaluate it")

        # ---- --json is JSON even when there is nothing to report
        emptydir = os.path.join(workdir, "empty")
        os.makedirs(emptydir)
        code, out = run([emptydir, "--json"])
        check(code == 0 and json.loads(out)["documents"] == [],
              "--json on a folder with no documents is still JSON  "
              "<-- pinned defect")
        code, out = run([sdedir, "--json"])
        check(code == 0 and json.loads(out)["workspaces"] == [],
              "so is --json on a folder holding only .sde files")
        code, out = run([emptydir])
        check(code == 0 and "no .aprx" in out,
              "without --json the sentence is unchanged")

        # ---- the report's own arithmetic: footer, tally, widths, labels
        def make_source(layer, present, path, workspace="DATABASE=a.gdb"):
            return Source("d.lyrx", "m", layer, "CIMStandardDataConnection",
                          "DS", "t", workspace, path, present)
        counted = Document("d.lyrx", OK, [make_source("A", False, "/r/a"),
                                          make_source("B", True, "/r/b"),
                                          make_source("C", None, None)], [])
        lines = report_lines([counted])
        check(lines[-1] == "1 document(s), 1 OK, 0 UNSUPPORTED, 3 source(s), "
              "1 missing, 1 unknown, 0 unreadable directory(s)",
              "the footer counts every source, the MISSING ones and the "
              "unknown ones"
              "  <-- pinned defect")
        check("workspaces: 3 source(s) across 3 workspace(s)" in lines,
              "the workspace summary counts the same sources")
        check(lines[1] == "   MISSING  " + "m > A".ljust(34) + " "
              + "DS".ljust(24) + " DATABASE=a.gdb",
              "a source row keeps its 34 and 24 column widths")
        check("      1  MISSING  DATABASE=a.gdb  -> /r/a" in lines,
              "a plan row names the resolved path after an arrow")
        check("      1  unknown  DATABASE=a.gdb" in lines,
              "a plan row with no path carries no arrow")
        bare = Document("e.lyrx", OK, [], [])
        lines = report_lines([bare])
        check("   (no data sources read)" in lines and lines[-1]
              == "1 document(s), 1 OK, 0 UNSUPPORTED, 0 source(s), "
              "0 missing, 0 unknown, 0 unreadable directory(s)",
              "a document with no sources says so and adds nothing to the footer"
              "  <-- pinned defect")

        # ---- a layer the document lists but its layers array does not
        leftover = json.loads(_fixture_layers_lyrx([
            ("Kept", _fixture_std("DATABASE=..\\a.gdb", "A")),
            ("Unlisted", _fixture_std(
                "SERVER=olddb;INSTANCE=sde:sqlserver:olddb;DATABASE=warehouse1",
                "B"))]))
        leftover["layers"] = leftover["layers"][:1]
        leftover_path = os.path.join(workdir, "Leftover.lyrx")
        with open(leftover_path, "w") as handle:
            json.dump(leftover, handle)
        leftover_doc = scan_document(leftover_path)
        check(sorted(s.layer for s in leftover_doc.sources)
              == ["Kept", "Unlisted"],
              "a layer the layers array does not list is still reported"
              "  <-- pinned defect")
        code, out = run([leftover_path, "--filter", "olddb"])
        check(code == 3 and "Unlisted" in out and "1 source(s)" in out,
              "--filter finds the host behind an unlisted layer"
              "  <-- pinned defect")

        # ---- a zip whose parts are XML but not CIM
        notcim_path = os.path.join(workdir, "NotCim.aprx")
        archive = zipfile.ZipFile(notcim_path, "w")
        archive.writestr("GISProject.xml",
                         "<Project><Name>annual report</Name></Project>")
        archive.close()
        notcim = scan_document(notcim_path)
        check(notcim.status == UNSUPPORTED
              and "no part is a CIM document" in notcim.notes,
              "a zip of XML that names no CIM type is UNSUPPORTED, not OK"
              "  <-- pinned defect")
        code, out = run([notcim_path])
        check(code == 1, "and the exit code says so  <-- pinned defect")

        # ---- a uri that is not a string must not end the scan
        oddly = json.loads(_fixture_layers_lyrx([
            ("Odd", _fixture_std("DATABASE=..\\a.gdb", "A"))]))
        oddly["layerDefinitions"][0]["uri"] = ["a"]
        oddly["mapDefinition"] = {"type": "CIMMap", "name": "M", "uri": 5}
        oddly_path = os.path.join(workdir, "Odd.lyrx")
        with open(oddly_path, "w") as handle:
            json.dump(oddly, handle)
        oddly_doc = scan_document(oddly_path)
        check([s.layer for s in oddly_doc.sources] == ["Odd"],
              "a layer or map uri that is not a string still reports its layer"
              "  <-- pinned defect")

        # ---- a reference to a part the document lacks is a note, not silence
        gone_path = os.path.join(workdir, "NoDefinition.lyrx")
        with open(gone_path, "w") as handle:
            json.dump({"type": "CIMLayerDocument",
                       "layers": ["CIMPATH=Gone.json"],
                       "layerDefinitions": []}, handle)
        gone_doc = scan_document(gone_path)
        check(gone_doc.status == UNSUPPORTED and gone_doc.sources == []
              and "Gone.json" in gone_doc.notes[0],
              "a layer reference naming no part makes the document "
              "UNSUPPORTED, not OK  <-- pinned defect")
        gone_zip = os.path.join(workdir, "Missing.aprx")
        with zipfile.ZipFile(gone_zip, "w") as archive:
            archive.writestr("Index.json", json.dumps(
                {"type": "CIMProject", "version": "3.6.0"}))
            archive.writestr("map/map.json", json.dumps(
                {"type": "CIMMap", "name": "M",
                 "layers": ["CIMPATH=Map/Gone.json"]}))
        check(scan_document(gone_zip).status == UNSUPPORTED,
              "and so does a project whose map references a missing part  "
              "<-- pinned defect")
        walk_dangling = []
        walk_layers({"a": {"type": "CIMGroupLayer", "layers": ["b", ""]}},
                    ["a"], dangling=walk_dangling)
        check(walk_dangling == ["b"],
              "an empty reference is not reported as dangling")

        # ---- fields read from a hostile or odd connection
        check(connection_facts({"type": "CIMStandardDataConnection",
                                "workspaceconnectionstring": 5,
                                "dataset": ["x"], "datasettype": 7})
              == ("CIMStandardDataConnection", "", "",
                  "CIMStandardDataConnection"),
              "a workspace, dataset or dataset type that is no string is "
              "dropped, not printed")
        check(oddly_doc.sources[0].to_dict()["datasetType"] == "esriDTTable",
              "--json carries the dataset type")
        unc_path = os.path.join(workdir, "Unc.lyrx")
        with open(unc_path, "w") as handle:
            handle.write(_fixture_layers_lyrx([
                ("U", _fixture_std("\\\\nosuchhost\\share\\x.gdb", "x"))]))
        check(scan_document(unc_path).sources[0].state == UNKNOWN,
              "scan_document stats no network share unless told to")
        secret_path = os.path.join(workdir, "SecretPath.lyrx")
        with open(secret_path, "w") as handle:
            handle.write(_fixture_layers_lyrx([
                ("S", _fixture_std("DATABASE=data/x.gdb?token=TOKX", "x"))]))
        secret_doc = scan_document(secret_path)
        shown = json.dumps(json_report([secret_doc])) + "".join(
            report_lines([secret_doc]))
        check("TOKX" not in shown and REDACTION in secret_doc.sources[0].path,
              "a secret inside the resolved path is redacted too"
              "  <-- pinned defect")
        for url_database in ("https://h/x?token=TOKX", "s3://bucket/k.gdb"):
            check(workspace_path("DATABASE=" + url_database) is None,
                  "a URL held in the DATABASE property is no folder path  "
                  "<-- pinned defect")
        url_path = os.path.join(workdir, "UrlDatabase.lyrx")
        with open(url_path, "w") as handle:
            handle.write(_fixture_layers_lyrx([
                ("D", _fixture_std("DATABASE=https://h/x?token=TOKX", "x"))]))
        check(scan_document(url_path).sources[0].state == UNKNOWN,
              "so a service URL named by DATABASE reads unknown, not MISSING"
              "  <-- pinned defect")

        # ---- credential spellings the first denylist missed
        spellings = (("ACCOUNT_KEY=KX", "KX"), ("AccountKey=KX", "KX"),
                     ("ACCOUNTKEY=KX", "KX"), ("ACCESS_KEY_ID=KX", "KX"),
                     ("SERVER=a;PW=PX;USER=u", "PX"), ("PASS=PX;USER=u", "PX"),
                     ("PASSPHRASE=PX", "PX"), ("SIGNATURE=SX", "SX"),
                     ("SESSIONID=SX", "SX"), ("Authorization=Bearer BX", "BX"),
                     ("BEARER=BX", "BX"),
                     ("URL=https://h/x?sig=SX&f=json", "SX"),
                     ("URL=https://h/x?api-key=KX", "KX"),
                     ("URL=https://h/x?key=KX&f=json", "KX"))
        check(all(secret not in redact(text) for text, secret in spellings),
              "pw, pass, sig, key, session and authorization values are "
              "redacted  <-- pinned defect")
        check(redact("URL=https://h/x?sig=SX&f=json")
              == "URL=https://h/x?sig=%s&f=json" % REDACTION,
              "a redacted query value keeps the other parameters")
        check(redact("SERVER=a;USER=u;AUTHENTICATION_MODE=DBMS")
              == "SERVER=a;USER=u;AUTHENTICATION_MODE=DBMS",
              "a connection string with no secret comes out unchanged")
        check("hunter2" not in redact("AUTHENTICATION_MODE=x PASSWORD=hunter2")
              and "hunter2" not in redact("AUTHENTICATION=PASSWORD=hunter2"),
              "a secret pair inside an AUTHENTICATION value is redacted")
        check(redact("URL=https://u:p@ss@h/x")
              == "URL=https://u:%s@h/x" % REDACTION,
              "a URL password holding an at sign is redacted whole"
              "  <-- pinned defect")
        auth_urls = [redact(u) for u in (
            "URL=https://h/x/FeatureServer?auth=abc123&f=json",
            "https://host/x?cookie=sess123", "https://host/x?creds=cred123",
            "https://host/x?authentication=OS&f=json")]
        check(all(x not in "".join(auth_urls[:3])
                  for x in ("abc123", "sess123", "cred123"))
              and auth_urls[0].endswith("&f=json")
              and auth_urls[3] == "https://host/x?authentication=OS&f=json",
              "auth, cookie and creds query values are redacted, the word "
              "authentication is not a marker  <-- pinned defect")
        check(redact("PASSWORD=a;b;USER=u;c")
              == "PASSWORD=%s;USER=u;c" % REDACTION,
              "a chunk after an ordinary property is kept, not swallowed")
        tail = [redact(t) for t in (
            "SERVER=h;DATABASE=d;USER=u;PASSWORD=ab;cd=ef",
            "PASSWORD=Pa;ss=word;SERVER=h", "PASSWORD=a;B=C;D=E;SERVER=h")]
        check(all(x not in "".join(tail) for x in ("ef", "word", "B=C", "D=E"))
              and tail[1].endswith(";SERVER=h") and tail[2].endswith(";SERVER=h")
              and tail[0].startswith("SERVER=h;DATABASE=d;USER=u;"),
              "a password holding a semicolon and an equals sign loses the "
              "whole tail  <-- pinned defect")

        # ---- usage errors exit 64, and a missing path still exits 2
        def parse_exit(argv):
            saved = sys.stderr
            sys.stderr = io.StringIO()
            try:
                _parse(argv)
            except SystemExit as exc:
                return exc.code
            finally:
                sys.stderr = saved
            return None
        check(all(parse_exit(argv) == 64 for argv in (
            [workdir, "--ap"], ["--bogus"], ["--diff", "a.lyrx"],
            [workdir, "--filter"])),
            "every parser error exits 64  <-- pinned defect")
        check(parse_exit([workdir]) is None,
              "a valid command line does not exit at the parser")
        child = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--ap", workdir],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child.communicate()
        check(child.returncode == 64,
              "the process itself exits 64 on --ap, not argparse's 2"
              "  <-- pinned defect")

        # ---- argument handling
        args = _parse([workdir])
        check(args.check_network is False, "--check-network defaults to OFF")
        check(args.apply is False, "--apply defaults to OFF")
        check(args.json is False, "--json defaults to OFF")
        check(args.strict is False, "--strict defaults to OFF")
        check(args.filter is None, "--filter defaults to nothing")
        check(args.diff is None, "--diff defaults to nothing")
        check(args.root == workdir, "the scan root is read")
        check(_parse(["--self-test"]).self_test, "--self-test parses")
        check(_parse([workdir, "--json"]).json is True, "--json is read")
        check(_parse([workdir, "--filter", "dbhost1"]).filter == "dbhost1",
              "--filter is read")
        check(_parse([workdir, "--check-network"]).check_network is True,
              "--check-network is read")
        check(_parse([workdir, "--apply"]).apply is True, "--apply is read")
        def prefix_refused(flag):
            saved = sys.stderr
            sys.stderr = io.StringIO()
            try:
                _parse([workdir, flag])
            except SystemExit:
                return True
            finally:
                sys.stderr = saved
            return False
        check(prefix_refused("--ap"),
              "a unique prefix of --apply is refused by the parser"
              "  <-- pinned defect")
        check(all(prefix_refused(f) for f in ("--a", "--appl", "--check")),
              "no shorter spelling of --apply or --check-network is accepted"
              "  <-- pinned defect")
        check(not prefix_refused("--apply") and not prefix_refused("--json"),
              "the full flag names still parse")
        check(_parse(["--diff", "a.lyrx", "b.lyrx"]).diff == ["a.lyrx", "b.lyrx"],
              "--diff takes exactly two documents")

        # ---- split workspaces: the names of one layer disagree
        def findings(workspace, dataset, feature_dataset=None):
            connection = _fixture_fd(workspace, dataset, feature_dataset)
            if feature_dataset is None:
                del connection["featureDataset"]
            return split_findings(_lower_keys(connection))

        check(findings(FIXTURE_SQL, "warehouse1.GIS.Hydrants",
                       "warehouse1.GIS.Water") == [],
              "a dataset and a feature dataset in one database agree")
        stale = findings(FIXTURE_SQL, "warehouse1.GIS.Hydrants",
                         "olddb.GIS.Water")
        check(len(stale) == 2
              and stale[0] == "dataset warehouse1.GIS.Hydrants and feature "
                              "dataset olddb.GIS.Water name different "
                              "workspaces"
              and stale[1] == "feature dataset olddb.GIS.Water is qualified "
                              "for database olddb, but the connection names "
                              "database warehouse1",
              "a feature dataset left on the old database is two findings"
              "  <-- pinned defect")
        old_name = findings(FIXTURE_SQL, "olddb.GIS.Hydrants")
        check(old_name == ["dataset olddb.GIS.Hydrants is qualified for "
                           "database olddb, but the connection names "
                           "database warehouse1"],
              "a repointed connection over a dataset still named for the old "
              "database is a finding  <-- pinned defect")
        check(len(findings(FIXTURE_SQL, "GIS.Hydrants", "SDE.Water")) == 1,
              "two owners in one feature dataset are a finding even when no "
              "database part is written")
        check(findings(FIXTURE_SQL, "warehouse1.GIS.Hydrants", "Water") == []
              and findings(FIXTURE_SQL, "Hydrants", "Water") == [],
              "an unqualified name proves nothing and says nothing")
        check(findings(FIXTURE_SQL, "warehouse1.GIS.Hydrants", "GIS.Water")
              == [], "a name with an owner only agrees on the owner")
        check(findings(FIXTURE_SQL, "WAREHOUSE1.gis.Hydrants",
                       "Warehouse1.GIS.Water") == [],
              "database and owner names compare without case")
        check(findings(FIXTURE_SQL, "GIS.Hydrants") == []
              and findings(FIXTURE_SQL, "x") == [],
              "a two-part name carries no database to compare")
        check(findings("DATABASE=..\\a.gdb", "Parcels.shp", "Roads.dwg")
              == [] and findings("DATABASE=C:\\cad", "Roads", "Parcels.dwg")
              == [],
              "a file workspace is never checked, a dot in a CAD or shapefile "
              "name is not a qualifier")
        check(findings("SERVER=a;INSTANCE=sde:oracle11g:a;DATABASE=b",
                       "x.GIS.Hydrants", "x.GIS.Water") == [],
              "a database part is compared on SQL Server connections only")
        check(findings("SERVER=a;INSTANCE=sde:oracle11g:a;DBCLIENT=sqlserver;"
                       "DATABASE=b", "x.GIS.Hydrants")
              != [] and findings("SERVER=a;INSTANCE=sde:sqlserver:a;"
                                 "DATABASE=b", "x.GIS.Hydrants") != [],
              "SQL Server is recognised by DBCLIENT or by INSTANCE alone")
        check(findings("SERVER=a;DBCLIENT=sqlserver", "x.GIS.Hydrants") == [],
              "no DATABASE property, no database comparison")
        check(split_findings(None) == []
              and split_findings({"workspaceconnectionstring": 5,
                                  "dataset": "a.b.c"}) == []
              and split_findings({"dataset": "a.b.c"}) == [],
              "a connection with no usable workspace string says nothing")
        check(split_findings({"workspaceconnectionstring": FIXTURE_SQL,
                              "dataset": ["a", "b"],
                              "featuredataset": 7}) == [],
              "a dataset or feature dataset that is no string says nothing")

        # ---- a workspace that is an .sde connection file
        sde_file = "DATABASE=%s" % os.path.join(workdir, "conns", "gone.sde")
        check(workspace_path(sde_file) is None
              and workspace_path(os.path.join(workdir, "conns", "A.SDE"))
              is None
              and workspace_path("DATABASE=C:\\gis\\parcels.gdb")
              == "C:\\gis\\parcels.gdb",
              "an .sde connection file is not a path whose presence says "
              "anything about the database  <-- pinned defect")
        check(findings(sde_file, "new.GIS.Roads", "old.GIS.Transport")
              == ["dataset new.GIS.Roads and feature dataset "
                  "old.GIS.Transport name different workspaces"]
              and findings(sde_file, "old.GIS.Roads", "old.GIS.Transport")
              == []
              and findings(os.path.join(workdir, "a.sde"), "new.GIS.Roads",
                           "old.GIS.Transport") != [],
              "an .sde workspace with no SERVER property still has its two "
              "names compared  <-- pinned defect")
        check(split_unchecked(_lower_keys(_fixture_fd(
                  sde_file, "Roads", "old.GIS.Transport")))
              and not split_unchecked(_lower_keys(_fixture_fd(
                  "DATABASE=" + workdir, "Roads", "old.GIS.Transport"))),
              "an .sde layer whose names cannot be compared is counted")
        sde_layers = _fixture_layers_lyrx([
            ("Roads", _fixture_fd(sde_file, "new.GIS.Roads",
                                  "old.GIS.Transport"))])
        sde_lyrx = os.path.join(workdir, "SdeFile.lyrx")
        with open(sde_lyrx, "w") as handle:
            handle.write(sde_layers)
        code, out = run([sde_lyrx])
        sde_source = scan_document(sde_lyrx).sources[0]
        check(code == 3 and sde_source.present is None
              and len(sde_source.split) == 1
              and out.count("! split workspace:") == 1,
              "a layer on an .sde file reads unknown, never present, and its "
              "split is reported, so the scan is not a clean exit 0  "
              "<-- pinned defect")

        split_layers = _fixture_layers_lyrx([
            ("Hydrants", _fixture_fd(FIXTURE_SQL, "warehouse1.GIS.Hydrants",
                                     "olddb.GIS.Water")),
            ("Mains", _fixture_fd(FIXTURE_SQL, "warehouse1.GIS.Mains",
                                  "warehouse1.GIS.Water"))])
        split_path = os.path.join(workdir, "Split.lyrx")
        with open(split_path, "w") as handle:
            handle.write(split_layers)
        split_doc = scan_document(split_path)
        check([len(s.split) for s in split_doc.sources] == [2, 0]
              and split_doc.status == OK,
              "scan_document carries the findings on the layer that has them")
        code, out = run([split_path])
        check(code == 3 and out.count("! split workspace:") == 2
              and "split workspaces: 2 finding(s)" in out
              and "hunter2" not in out,
              "the text report prints each finding under its layer, no "
              "secret, and exits 3 because its sources are unknown")
        code, out = run([split_path, "--filter", "Mains"])
        check("split workspace" not in out,
              "--filter hides the findings of a layer it hides")
        code, out = run([split_path, "--filter", "olddb"])
        check(out.count("! split workspace:") == 2 and code == 3,
              "--filter on a name only the feature dataset holds still shows "
              "the split layer, and the scan is not a clean exit 0  "
              "<-- pinned defect")
        code, out, _err = capture([split_path, "--json"])
        payload = json.loads(out)["documents"][0]["sources"]
        check([len(s["split"]) for s in payload] == [2, 0]
              and "hunter2" not in out,
              "--json carries the findings as a list on every source")
        code, out = run([os.path.join(workdir, "Odd.lyrx")])
        check("split workspace" not in out,
              "a scan with no split prints no split line")
        joined_split = _fixture_layers_lyrx([
            ("Joined", {"type": "CIMRelQueryTableDataConnection",
                        "sourceTable": _fixture_std(FIXTURE_GDB, "Parcels"),
                        "destinationTable": _fixture_fd(
                            FIXTURE_SQL, "olddb.GIS.Owners",
                            "olddb.GIS.Land")})])
        joined_path = os.path.join(workdir, "JoinedSplit.lyrx")
        with open(joined_path, "w") as handle:
            handle.write(joined_split)
        check(sorted(len(s.split) for s in scan_document(joined_path).sources)
              == [0, 2],
              "a split inside the table a layer joins is reported on that row")
        xml_path = os.path.join(workdir, "SplitXml.aprx")
        archive = zipfile.ZipFile(xml_path, "w")
        archive.writestr(
            "Map/fd.xml",
            '<CIMFeatureLayer xsi:type="typens:CIMFeatureLayer" %s>'
            '<Name>Hydrants</Name>'
            '<FeatureTable xsi:type="typens:CIMFeatureTable">'
            '<DataConnection xsi:type="typens:CIMFeatureDatasetDataConnection">'
            '<WorkspaceConnectionString>%s</WorkspaceConnectionString>'
            '<Dataset>warehouse1.GIS.Hydrants</Dataset>'
            '<FeatureDataset>olddb.GIS.Water</FeatureDataset>'
            '</DataConnection></FeatureTable></CIMFeatureLayer>'
            % (FIXTURE_NS, FIXTURE_SQL))
        archive.close()
        check([len(s.split) for s in scan_document(xml_path).sources] == [2],
              "the XML serialisation of a feature dataset connection is read "
              "too")

        # ---- a layer whose names could not be compared says so
        def unchecked(workspace, dataset, feature_dataset):
            return split_unchecked(_lower_keys(
                _fixture_fd(workspace, dataset, feature_dataset)))

        check(unchecked(FIXTURE_SQL, "Hydrants", "Water")
              and unchecked(FIXTURE_SQL, "warehouse1.GIS.Hydrants", "Water")
              and unchecked(FIXTURE_SQL, "Hydrants", "GIS.Water"),
              "a feature dataset layer with an unqualified name could not be "
              "compared  <-- pinned defect")
        check(unchecked(FIXTURE_SQL, "warehouse2.GIS.Hydrants", "GIS.Water")
              and unchecked(FIXTURE_SQL, "GIS.Hydrants", "warehouse1.GIS.Water"),
              "a database-qualified name beside an owner-qualified one could "
              "not be compared on the database  <-- pinned defect")
        check(not unchecked(FIXTURE_SQL, "GIS.Hydrants", "GIS.Water")
              and not unchecked(FIXTURE_SQL, "warehouse1.GIS.Hydrants",
                                "warehouse1.GIS.Water")
              and not unchecked("DATABASE=..\\a.gdb", "Parcels", "Roads")
              and not unchecked(FIXTURE_SQL, "Hydrants", "")
              and not split_unchecked(None)
              and not split_unchecked({"workspaceconnectionstring": 5,
                                       "dataset": "a", "featuredataset": "b"})
              and not split_unchecked({"workspaceconnectionstring": FIXTURE_SQL,
                                       "dataset": "a"}),
              "two qualified names, a file workspace, no feature dataset and "
              "no usable connection are not counted")
        unq_path = os.path.join(workdir, "Unq.lyrx")
        with open(unq_path, "w") as handle:
            handle.write(_fixture_layers_lyrx([
                ("Hydrants", _fixture_fd(FIXTURE_SQL, "Hydrants", "Water")),
                ("Mains", _fixture_fd(FIXTURE_SQL, "warehouse1.GIS.Mains",
                                      "warehouse1.GIS.Water"))]))
        code, out, err = capture([unq_path])
        check(code == 3 and "split check: 1 feature dataset layer(s) had "
              "unqualified or unequally qualified names and could not be "
              "compared" in out
              and "split workspace" not in out,
              "the text report counts the layers it could not compare, and "
              "exits 3 because its sources are unknown  <-- pinned defect")
        payload = json.loads(capture([unq_path, "--json"])[1])
        check(payload["split_unchecked_sources"] == 1
              and [s["splitUnchecked"] for s
                   in payload["documents"][0]["sources"]] == [True, False],
              "--json carries the count and the flag on the layer")

        # ---- unknown is counted, and a stat that fails is not MISSING
        check(payload["unknown_sources"] == 2 and payload["missing_sources"] == 0
              and "2 unknown" in out.splitlines()[-1]
              and err.startswith("unknown: 2 source(s) are unknown"),
              "the footer and --json count the unknown sources, and a scan "
              "that could not tell exits 3 with no flag  <-- pinned defect")
        code, out = run([unq_path, "--strict"])
        check(code == 3 and "strict: 2 source(s) are MISSING or unknown" in out,
              "--strict turns unknown sources into exit 3  <-- pinned defect")
        code, out = run([unq_path, "--strict", "--filter", "nomatchanywhere"])
        check(code == 0 and "strict:" not in out,
              "--strict counts only the sources --filter shows")
        present_path = os.path.join(workdir, "Present.lyrx")
        with open(present_path, "w") as handle:
            handle.write(_fixture_layers_lyrx([
                ("Here", _fixture_std("DATABASE=" + workdir, "x"))]))
        check(run([present_path, "--strict"])[0] == 0
              and unverified_sources([scan_document(present_path)]) == 0,
              "--strict exits 0 when every source is present")
        gone_path = os.path.join(workdir, "Gone.lyrx")
        with open(gone_path, "w") as handle:
            handle.write(_fixture_layers_lyrx([
                ("Dropped", _fixture_std("DATABASE=no-such.gdb", "x"))]))
        code, out = run([gone_path])
        check(code == 0 and "1 missing, 0 unknown" in out
              and run([gone_path, "--strict"])[0] == 3,
              "a MISSING source alone exits 0 and --strict makes it 3, "
              "while an unknown source is 3 with no flag")
        check(run([os.path.join(workdir, "NoSuch.lyrx"), "--strict"])[0] == 2
              and run([unq_path, "--strict", "--json"])[0] == 3,
              "--strict keeps exit 2 for a missing path and works with --json")
        real_stat = os.stat

        def refuse(_path):
            raise PermissionError(13, "Permission denied")
        os.stat = refuse
        try:
            denied = path_exists(workdir)
        finally:
            os.stat = real_stat
        check(denied is None and path_exists(workdir) is True
              and path_exists(os.path.join(workdir, "no-such-x")) is False
              and path_exists(workdir + "\0x") is False,
              "a stat refused for any reason but absence is unknown, not "
              "MISSING  <-- pinned defect")
        def no_host(_path):
            error = FileNotFoundError(2, "The network path was not found")
            error.winerror = 53
            raise error

        def no_share(_path):
            error = FileNotFoundError(2, "The network name cannot be found")
            error.winerror = 67
            raise error
        check(path_exists("x", no_host) is None
              and path_exists("x", no_share) is False,
              "a UNC host that does not answer (winerror 53) is unknown, a "
              "share the host lacks (winerror 67) is MISSING  <-- pinned "
              "defect")
        check(check_presence(workdir, False, lambda _p: None) is None,
              "check_presence passes an unknown stat on")

        # ---- a UNC share spelled in the NT namespace is still a network path
        nt_unc = (chr(92) + "??" + chr(92) + "UNC" + chr(92) + "nohost"
                  + chr(92) + "share" + chr(92) + "x")
        stats = []
        spy = lambda path: stats.append(path)
        check(is_network_path(nt_unc) and is_network_path(
                  nt_unc.replace(chr(92), "/"))
              and is_windows_absolute(nt_unc)
              and not is_network_path(chr(92) + "??" + chr(92) + "C:"
                                      + chr(92) + "x")
              and is_network_path(chr(92) + "??" + chr(92) + "GLOBALROOT")
              and resolve(nt_unc, workdir, isabs=lambda _p: True)
              == resolve(nt_unc, workdir, isabs=lambda _p: False) == nt_unc,
              "a path in the NT namespace is a network path, whatever "
              "os.path.isabs says of it  <-- pinned defect")
        check(check_presence(resolve(nt_unc, workdir, isabs=lambda _p: True),
                             False, spy, windows=True) is None
              and check_presence(nt_unc, False, spy, windows=False) is None
              and stats == [],
              "no stat goes out to a NT-namespace share without the flag  "
              "<-- pinned defect")

        # ---- a deleted shapefile leaves its folder behind
        shpdir = os.path.join(workdir, "shp")
        os.makedirs(os.path.join(shpdir, "data"))
        for name in ("Roads.SHP", "parcels.dbf"):
            with open(os.path.join(shpdir, "data", name), "w") as handle:
                handle.write("x")
        check(dataset_files("roads.shp", "FileGDB") == ("roads.shp",)
              and dataset_files("roads", "Shapefile")
              == ("roads.shp", "roads.dbf")
              and dataset_files("roads", "FileGDB") == ()
              and dataset_files("roads", 5) == ()
              and dataset_files("sub/roads.shp", "Shapefile") == ()
              and dataset_files("", "Shapefile") == (),
              "a file dataset is named by its extension or by a Shapefile "
              "workspace, and nothing else is asked about")
        check(dataset_in_folder(frozenset(["a.shp"]), ("a.shp", "a.dbf"))
              is True
              and dataset_in_folder(frozenset(["b.shp"]), ("a.shp",))
              is False
              and dataset_in_folder(None, ("a.shp",)) is None
              and read_folder(os.path.join(shpdir, "data"))
              == frozenset(["roads.shp", "parcels.dbf"])
              and read_folder(os.path.join(shpdir, "nope")) is None,
              "the folder listing is lower-cased and an unreadable one is "
              "unknown")
        shp_path = os.path.join(shpdir, "Shp.lyrx")
        shp_layers = []
        for name, dataset, factory in (
                ("Here", "roads.shp", "FileGDB"),
                ("Gone", "roads2.shp", "FileGDB"),
                ("Dbf", "parcels", "Shapefile"),
                ("Lost", "lost", "Shapefile"),
                ("Deep", "sub/x.shp", "Shapefile"),
                ("Plain", "Parcels", "FileGDB")):
            connection = _fixture_std("DATABASE=data", dataset)
            connection["workspaceFactory"] = factory
            shp_layers.append((name, connection))
        with open(shp_path, "w") as handle:
            handle.write(_fixture_layers_lyrx(shp_layers))
        shp_states = dict((s.layer, s.state)
                          for s in scan_document(shp_path).sources)
        check(shp_states == {"Here": PRESENT, "Gone": MISSING, "Dbf": PRESENT,
                             "Lost": MISSING, "Deep": PRESENT,
                             "Plain": PRESENT},
              "a shapefile deleted from a folder that is there is MISSING, "
              "not present  <-- pinned defect")
        code, out = run([shp_path])
        check(code == 0 and "2 missing, 0 unknown" in out,
              "and the scan counts both in the footer")

        # ---- a file geodatabase that is there but no longer lists the dataset
        def catalog(*names):
            return b"".join(
                (bytes([len(n)]) if len(n) < 128 else bytes(
                    [len(n) & 0x7F | 0x80, len(n) >> 7]))
                + n.encode("ascii") + b"\0\0"
                for n in ("GDB_SystemCatalog",) + names)
        listed = catalog("Parcels", "Roads_old")
        check(dataset_in_catalog(listed, "Parcels") is True
              and dataset_in_catalog(listed, "parcels") is True
              and dataset_in_catalog(listed, "GIS.Parcels") is True
              and dataset_in_catalog(listed, "Roads") is False
              and dataset_in_catalog(listed, "Gone") is False,
              "the catalog answers on whole names, without case, "
              "so Roads is not found inside Roads_old  <-- pinned defect")
        wide = b"".join(bytes([2 * len(n)]) + n.encode("utf-16-le") + b"\0\0"
                        for n in ("GDB_SystemCatalog", "Parcels"))
        check(dataset_in_catalog(wide, "Parcels") is True
              and dataset_in_catalog(wide, "Roads") is False
              and dataset_in_catalog(wide, "x" * 64) is False,
              "a catalog that stores its names as UTF-16 is read too")
        longname = "n" * 130
        check(dataset_in_catalog(catalog(longname), longname) is True
              and dataset_in_catalog(catalog("m" * 130), longname) is False,
              "a name over 127 bytes carries a two-byte length")
        check(dataset_in_catalog(None, "Parcels") is None
              and dataset_in_catalog(listed, "") is None
              and dataset_in_catalog(listed, "x" * 128) is False
              and dataset_in_catalog(listed, "Parc\u00e9s") is None
              and dataset_in_catalog(b"\0" * 40, "Parcels") is None,
              "no catalog, no name, a name it cannot match and a table that "
              "does not list itself all answer unknown")
        gdbs = os.path.join(workdir, "gdbs")
        for name, table in (("ok.gdb", listed), ("junk.gdb", b"\0" * 40)):
            os.makedirs(os.path.join(gdbs, name))
            with open(os.path.join(gdbs, name, "a00000001.gdbtable"),
                      "wb") as handle:
                handle.write(table)
        os.makedirs(os.path.join(gdbs, "empty.gdb"))
        with open(os.path.join(gdbs, "file.gdb"), "w") as handle:
            handle.write("not a folder")
        gdb_path = os.path.join(gdbs, "Gdb.lyrx")
        with open(gdb_path, "w") as handle:
            handle.write(_fixture_layers_lyrx([
                ("Here", _fixture_std("DATABASE=ok.gdb", "Parcels")),
                ("Dropped", _fixture_std("DATABASE=ok.gdb", "Gone")),
                ("Junk", _fixture_std("DATABASE=junk.gdb", "Parcels")),
                ("Empty", _fixture_std("DATABASE=empty.gdb", "Parcels")),
                ("AFile", _fixture_std("DATABASE=file.gdb", "Parcels")),
                ("Folder", _fixture_std("DATABASE=ok.gdb", "")),
                ("Shapes", _fixture_std("DATABASE=.", "Parcels"))]))
        check([s.state for s in scan_document(gdb_path).sources]
              == [PRESENT, MISSING, UNKNOWN, UNKNOWN, UNKNOWN, PRESENT,
                  PRESENT],
              "a dropped feature class in a geodatabase that is there is "
              "MISSING, one the catalog cannot answer for is unknown  "
              "<-- pinned defect")
        gdb_rows = group_by_workspace(scan_document(gdb_path).sources)
        check(sorted((g["state"], g["count"]) for g in gdb_rows
                     if g["workspace"] == "DATABASE=ok.gdb")
              == [(MISSING, 1), (PRESENT, 2)],
              "datasets of one geodatabase with two verdicts are two plan "
              "rows  <-- pinned defect")
        check(read_catalog(os.path.join(gdbs, "ok.gdb")) == listed
              and read_catalog(os.path.join(gdbs, "empty.gdb")) is None,
              "the catalog is the first table of the folder")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    return tally.finish()


# ----------------------------------------------------------------------- cli

class _Parser(argparse.ArgumentParser):
    """An ArgumentParser whose usage errors exit 64, not argparse's 2.

    Exit 2 is "the scan path does not exist". A job with a mistyped flag must
    not read like a missing share.
    """

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(64, "%s: error: %s\n" % (self.prog, message))


def _parse(argv):
    parser = _Parser(
        prog="cimscan.py",
        allow_abbrev=False,
        description="Report every data source in a tree of .aprx, .lyrx, .mapx "
                    "and .pagx files with no ArcGIS licence, and refuse to call "
                    "an unreadable project a clean one.",
        epilog="cimscan never writes to a document. The only outbound action is "
               "checking whether a network path exists. A UNC path waits for "
               "--apply or --check-network, but a drive letter mapped to a "
               "share is checked without either. The share host comes from "
               "the document, so scan only documents you trust.",
    )
    parser.add_argument("root", nargs="?",
                        help="folder to walk, or a single document")
    parser.add_argument("--filter", default=None,
                        help="report only sources whose workspace, path, "
                             "dataset, layer, map or connection type contains "
                             "this text, or whose split finding does")
    parser.add_argument("--json", action="store_true",
                        help="emit the scan as JSON instead of the text report")
    parser.add_argument("--contents", action="store_true",
                        help="also list the maps, layers, hidden layers, "
                             "definition queries, SQL and layout text")
    parser.add_argument("--diff", nargs=2, metavar=("BEFORE", "AFTER"),
                        default=None,
                        help="compare two layer documents semantically instead "
                             "of scanning a tree: source, feature dataset, "
                             "definition query, renderer field, connection "
                             "type")
    parser.add_argument("--check-network", dest="check_network",
                        action="store_true",
                        help="stat paths on UNC network shares. Off by default "
                             "because a switched-off server blocks every stat "
                             "for the full SMB timeout.")
    parser.add_argument("--apply", action="store_true",
                        help="authorise the one outbound action, the same as "
                             "--check-network. Nothing is ever written.")
    parser.add_argument("--strict", action="store_true",
                        help="also exit 3 when a shown source is MISSING. "
                             "Without it, only an unknown source gives exit 3")
    parser.add_argument("--self-test", dest="self_test", action="store_true",
                        help="run the offline assertions and exit")
    return parser.parse_args(argv)


def _run_diff(args):
    for path in args.diff:
        if os.path.isdir(path):
            print("error: --diff takes documents, and %s is a folder"
                  % printable(path),
                  file=sys.stderr)
            return 64
        if not os.path.isfile(path):
            print("error: no such document: %s" % printable(path),
                  file=sys.stderr)
            return 2
    documents = []
    for path in args.diff:
        named = not_cim_note(path)
        if named:
            print("error: %s is %s: %s" % (printable(path), UNSUPPORTED,
                                             printable(named)),
                  file=sys.stderr)
            return 1
        try:
            handle = open(path, "rb")
            try:
                root = parse_cim(handle.read())
            finally:
                handle.close()
            if not is_cim_root(root):
                raise ValueError("the root object is not a CIM document")
            documents.append(root)
        except Exception as exc:
            print("error: %s is %s: %s" % (printable(path), UNSUPPORTED,
                                             printable(exc)),
                  file=sys.stderr)
            return 1
    dangling = []
    changes = diff_documents(documents[0], documents[1], dangling)
    if args.json:
        print(json.dumps([{"change": c[0], "layer": c[1],
                           "before": c[2], "after": c[3]} for c in changes],
                         indent=2))
    else:
        for line in diff_lines(changes):
            print(line)
    if dangling:
        # A damaged document hides layers, so no answer above is a clean one.
        for reference in sorted(set(dangling)):
            print("error: %s: a layer reference names no part of the "
                  "document: %s" % (UNSUPPORTED, printable(reference)),
                  file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    args = _parse(sys.argv[1:] if argv is None else argv)

    # A layer name can hold characters the console codepage cannot encode. With
    # a cp1252 stdout, which is what a scheduled task on a Windows file server
    # gets, one such name ended the run with a UnicodeEncodeError and lost a
    # report that was already complete. Replace those characters instead.
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass

    if args.self_test:
        return self_test()
    if args.diff:
        if args.root:
            print("error: --diff takes exactly two documents and no folder",
                  file=sys.stderr)
            return 64
        return _run_diff(args)

    if not args.root:
        print("error: a folder or a document is required. Use --self-test to "
              "verify the tool without any ArcGIS data.", file=sys.stderr)
        return 64
    if not os.path.exists(args.root):
        print("error: no such path: %s" % printable(args.root),
              file=sys.stderr)
        return 2

    unreadable = []
    paths = find_documents(args.root, unreadable)
    # --json always prints JSON, so a consumer never meets a sentence.
    if not paths and not unreadable and not args.json:
        print("no .aprx, .lyrx, .mapx or .pagx documents under %s"
              % printable(args.root))
        return 0

    check_network = args.check_network or args.apply
    documents = [scan_document(p, check_network) for p in paths]

    if args.json:
        print(json.dumps(json_report(documents, args.filter, args.root,
                                     unreadable, args.contents), indent=2))
    else:
        for line in report_lines(documents, args.filter, unreadable,
                                 args.contents):
            print(line)

    # An unreadable document is the failure this tool exists to surface, so it
    # has to reach the exit code. A pipeline that only reads stdout still stops.
    # A directory the walk could not list is that same failure one level up:
    # the documents inside it were never scanned and never counted.
    if unreadable or any(d.status == UNSUPPORTED for d in documents):
        return 1
    states = (MISSING, UNKNOWN) if args.strict else (UNKNOWN,)
    unverified = unverified_sources(documents, args.filter, states)
    if unverified:
        print("%s: %d source(s) are %s" % (
            ("strict", unverified, "MISSING or unknown") if args.strict else
            ("unknown", unverified, "unknown, so this run is not a clean one")),
            file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
