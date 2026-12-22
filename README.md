# cimscan

Report every data source in a tree of .aprx, .lyrx, .mapx and .pagx files with no ArcGIS licence, and refuse to call an unreadable project a clean one.

An analyst leaves and nobody knows which of the projects on the shared drive still point at the
SDE instance you are decommissioning on Friday. In the author's experience the way to check is
opening each project in Pro and waiting for red exclamation marks. That needs a licensed seat and
cannot run on the file server where the projects live.

So nobody checks. On Monday the planning map book opens broken, with no record of what those layers
used to point at.

Esri's own answer is `arcpy.mp.ArcGISProject.listBrokenDataSources()`, which "Returns a Python list
of Layer and/or Table objects that have broken connections to their original source data for all
maps in a project"
([Esri documentation](https://doc.esri.com/en/arcgis-pro/latest/arcpy/mapping/arcgisproject-class.html)).
It understands every layer type Pro understands and follows the format as it changes. It needs
arcpy and a licence on the machine that runs it. `cimscan` reads the project files directly, so it
runs where the projects live, and it lists every source and not only the broken ones. See
[Why not arcpy](#why-not-arcpy).

```
$ python cimscan.py --self-test
cimscan self-test: no arcpy, no licence, no network
--------------------------------------------------------------------
...
PASS  a stored portal TOKEN never survives redaction  <-- pinned defect
...
PASS  a token in a service URL query string is redacted too  <-- pinned defect
...
PASS  dbclient with no SERVER or INSTANCE is still a remote database  <-- pinned defect
PASS  db_connection_properties with no SERVER or INSTANCE is still a remote database  <-- pinned defect
...
PASS  a layer whose only change is its feature dataset is reported  <-- pinned defect
...
PASS  a password holding an ampersand is redacted whole  <-- pinned defect
PASS  a password holding a semicolon loses its tail too  <-- pinned defect
PASS  a quoted password holding a semicolon is one value  <-- pinned defect
...
PASS  a token in the query of a URL= property is redacted  <-- pinned defect
...
PASS  a password in URL userinfo is redacted, the user kept  <-- pinned defect
...
PASS  a joined layer reports its source and destination tables  <-- pinned defect
...
PASS  --filter finds the server hidden behind a join  <-- pinned defect
...
PASS  --diff sees a repoint of the joined table  <-- pinned defect
PASS  repointing the first of two same-named layers is reported  <-- pinned defect
...
PASS  --diff of two JSON files that are not CIM exits 1  <-- pinned defect
...
PASS  a drive path on a POSIX host is unknown, not MISSING  <-- pinned defect
PASS  a UNC path on a POSIX host is unknown even with --check-network  <-- pinned defect
...
PASS  a drive letter the session does not have is unknown, not MISSING  <-- pinned defect
...
PASS  --json on a folder with no documents is still JSON  <-- pinned defect
...
PASS  the footer counts every source, the MISSING ones and the unknown ones  <-- pinned defect
...
PASS  a layer the layers array does not list is still reported  <-- pinned defect
...
PASS  a zip of XML that names no CIM type is UNSUPPORTED, not OK  <-- pinned defect
...
PASS  a layer or map uri that is not a string still reports its layer  <-- pinned defect
PASS  a layer reference naming no part makes the document UNSUPPORTED, not OK  <-- pinned defect
PASS  and so does a project whose map references a missing part  <-- pinned defect
...
PASS  a secret inside the resolved path is redacted too  <-- pinned defect
PASS  a URL held in the DATABASE property is no folder path  <-- pinned defect
PASS  a URL held in the DATABASE property is no folder path  <-- pinned defect
PASS  so a service URL named by DATABASE reads unknown, not MISSING  <-- pinned defect
PASS  pw, pass, sig, key, session and authorization values are redacted  <-- pinned defect
...
PASS  a URL password holding an at sign is redacted whole  <-- pinned defect
PASS  auth, cookie and creds query values are redacted, the word authentication is not a marker  <-- pinned defect
...
PASS  every parser error exits 64  <-- pinned defect
...
PASS  the process itself exits 64 on --ap, not argparse's 2  <-- pinned defect
...
PASS  a unique prefix of --apply is refused by the parser  <-- pinned defect
PASS  no shorter spelling of --apply or --check-network is accepted  <-- pinned defect
PASS  the full flag names still parse
...
PASS  a feature dataset left on the old database is two findings  <-- pinned defect
PASS  a repointed connection over a dataset still named for the old database is a finding  <-- pinned defect
...
PASS  an .sde connection file is not a path whose presence says anything about the database  <-- pinned defect
PASS  an .sde workspace with no SERVER property still has its two names compared  <-- pinned defect
...
PASS  a layer on an .sde file reads unknown, never present, and its split is reported, so the scan is not a clean exit 0  <-- pinned defect
...
PASS  a feature dataset layer with an unqualified name could not be compared  <-- pinned defect
...
PASS  the text report counts the layers it could not compare, and exits 3 because its sources are unknown  <-- pinned defect
...
PASS  the footer and --json count the unknown sources, and a scan that could not tell exits 3 with no flag  <-- pinned defect
PASS  --strict turns unknown sources into exit 3  <-- pinned defect
...
PASS  a stat refused for any reason but absence is unknown, not MISSING  <-- pinned defect
PASS  a UNC host that does not answer (winerror 53) is unknown, a share the host lacks (winerror 67) is MISSING  <-- pinned defect
...
PASS  a dropped feature class in a geodatabase that is there is MISSING, one the catalog cannot answer for is unknown  <-- pinned defect
PASS  datasets of one geodatabase with two verdicts are two plan rows  <-- pinned defect
...
--------------------------------------------------------------------
371 assertions, 0 failed
```

## Requirements

Python 3.9 or newer, run on 3.9, 3.10, 3.11, 3.12 and 3.13. Standard library only: `zipfile`, `xml.etree.ElementTree`, `json`, `os`, `re`,
`argparse`. No `arcpy`, no ArcGIS licence, no install step. It ran on a conda clone of ArcGIS Pro's Python (see Limits) and on a
plain `python3` on a file server.

```
git clone https://github.com/uhsear/cimscan.git
```

## Quick start

```
python cimscan.py --self-test
python cimscan.py \\fileserver\projects
```

## Usage

Scan a tree, grep it for the server you are retiring, then export the result.

```
python cimscan.py \\fileserver\projects
python cimscan.py \\fileserver\projects --filter sde:sqlserver:dbhost1
python cimscan.py \\fileserver\projects --json > sources.json
python cimscan.py project.aprx --contents
python cimscan.py --diff before.lyrx after.lyrx
```

| Flag | Default | What it does |
|---|---|---|
| `root` | none | Folder to walk, or one document. Required unless `--diff` or `--self-test`. An `.sde` is named and refused, see below. |
| `--filter` | none | Report only sources whose workspace, path, dataset, layer, map or connection type contains this text, or whose split finding does. A split finding names the feature dataset, so a filter for the old server still shows the layer that kept its name. |
| `--json` | off | Emit the scan as JSON instead of the text report. |
| `--contents` | off | Also list the maps, layers, tables, definition queries, SQL and layout text. See [What is in a project](#what-is-in-a-project). |
| `--diff BEFORE AFTER` | none | Compare two layer documents semantically instead of scanning a tree. Takes no folder. |
| `--check-network` | off | Stat paths on UNC network shares. |
| `--apply` | off | The same authorisation as `--check-network`. Nothing is ever written. The name follows the write gate of the other tools in this portfolio, and here it gates one network stat because the tool has no write to gate. |
| `--strict` | off | Also exit 3 when any shown source is `MISSING`. A shown `unknown` source exits 3 with no flag, so a job does not read exit 0 as "the data is there". A `--filter` limits what it counts. |
| `--self-test` | off | Run the offline assertions and exit. |

The UNC check is off by default because a stat against a server that is already switched off blocks
for the full SMB timeout. One stat on an unreachable documentation-range address (192.0.2.1) took
21 seconds on the Windows host here, so three hundred layers on a decommissioned box cost about
two hours. Local paths are checked without the flag, and so is a drive letter mapped to a share (see
Limits); the flag gates the `\host` and `//host` round trip. The share host is read from the
document, and Windows connects to it to answer the stat. That connection can send the scanning
account's NTLM credentials to the host the document names, so use `--check-network` and `--apply`
only on documents you trust.

The parser refuses abbreviated flags (`allow_abbrev=False`). `--ap` is an error and not `--apply`,
so the one flag that authorises an outbound action cannot be typed by accident. The parser exits 64
on that error and on every other bad command line.

The UNC check was run for real by hand on Windows against the administrative share of the machine
itself, and not in the self-test, because a share is specific to a host. The tool has no HTTP code
and opens no socket, so there is no `http.server` stub to point it at. The round trip is Windows
answering a stat, and a local stub cannot stand in for that. The self-test pins the decision
(`--check-network` turns the stat on, a UNC path is otherwise `unknown`) with an injected stat:

```
$ python cimscan.py Loop.lyrx --check-network
== Loop.lyrx  [OK]
   present  (no map) > Here                    x                        DATABASE=\\localhost\C$\Windows
   MISSING  (no map) > Gone                    x                        DATABASE=\\localhost\C$\no-such-folder-cimscan

workspaces: 2 source(s) across 2 workspace(s)
      1  present  DATABASE=\\localhost\C$\Windows  -> \\localhost\C$\Windows
      1  MISSING  DATABASE=\\localhost\C$\no-such-folder-cimscan  -> \\localhost\C$\no-such-folder-cimscan

1 document(s), 1 OK, 0 UNSUPPORTED, 2 source(s), 1 missing, 0 unknown, 0 unreadable directory(s)
```

Without the flag the same two rows read `unknown`.

## What it reports

For every layer and standalone table in every document:

- The map or layout that holds it, and its name.
- The connection type, for example `CIMStandardDataConnection` or `CIMSqlQueryDataConnection`.
- The workspace connection string, with every secret redacted.
- The dataset it asks for, or the query name when a query layer has no dataset.
- Whether the resolved path is on disk right now: `present`, `MISSING`, or `unknown`. For a file
  geodatabase, whether it still lists the dataset too. See
  [A geodatabase that lost a feature class](#a-geodatabase-that-lost-a-feature-class).
- A `split workspace` finding when the names of one layer disagree about where its data lives. See
  [Split workspaces](#split-workspaces).

`unknown` is a third verdict on purpose. A feature service and a remote geodatabase have no local
path to check, and calling them `MISSING` would bury the file geodatabases that really are gone.
A database reached through an `.sde` connection file is `unknown` too: the file only holds an
address, so finding it says nothing about the database, and the file is never opened.
A Windows path (a drive letter or a UNC share) read on a Linux host is `unknown` too. The host
cannot evaluate it, so a layer on `C:\gis\parcels.gdb` is not `MISSING` just because the file
server has no `C:` drive. A drive letter the running Windows session does not have is `unknown`
for the same reason. A scheduled task does not see the drives a user mapped, and its `X:` root does
not exist, so every layer on it would otherwise read as gone. The same document gives the same verdict on every host that can answer,
and `unknown` on every host that cannot.

`unknown` is neither clean nor gone: the tool could not tell. The footer counts it beside `missing`,
and `--json` carries `missing_sources` and `unknown_sources`. A scan that shows any `unknown`
source exits 3 with no flag, because exit 0 would say the data is there. A scan full of `MISSING` still exits 0 and
`--strict` makes it 3. A path that cannot be statted for any reason except absence is `unknown` as
well. `os.path.exists` answers False for every stat failure, so a folder behind a parent the
scanning account may not read used to print `MISSING`. Run as a non-root user on Linux, a
`DATABASE=blocked/inner.gdb` under a folder of mode 000 now prints `unknown`.

On Windows a UNC host that is switched off or misnamed fails the stat with `FileNotFoundError`,
the same class as an absent file. Python exposes the Windows error code as `winerror`. Code 53,
`ERROR_BAD_NETPATH` ("The network path was not found"), means the host did not answer, so it reads
`unknown`. Code 67, `ERROR_BAD_NET_NAME` ("The network name cannot be found"), means a host
answered and has no such share, so it reads `MISSING`. Both codes are listed on Microsoft's
[System Error Codes (0-499)](https://learn.microsoft.com/en-us/windows/win32/debug/system-error-codes--0-499-)
page. I confirmed on Windows that a stat of a share on `192.0.2.1` and of one on an unknown
host name both raise 53, and that a stat of a missing share on `localhost` raises 67. An unreachable host can still take the full SMB timeout
(about 21 seconds for `192.0.2.1`) before it answers `unknown`.

Sources are then grouped by workspace, because four layers on one `.sde` are one decommissioning
decision and not four. The fixture project the self-test builds is a zip of CIM XML parts. A
second fixture is a zip of JSON parts, which is the layout ArcGIS Pro 3.6 writes for an `.aprx`
(see the format facts below). Scanning the XML fixture:

```
$ python cimscan.py p20/Planning.aprx
== p20/Planning.aprx  [OK]
   MISSING  Planning > Buried Parcels          Parcels                  DATABASE=..\commondata\parcels.gdb
   unknown  Planning > Zoning A                GIS.Zoning_a             SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***;AUTHENTICATION_MODE=DBMS
   ...
   MISSING  Planning > Owner Lookup            Owners                   DATABASE=..\commondata\parcels.gdb

workspaces: 7 source(s) across 2 workspace(s)
      2  MISSING  DATABASE=..\commondata\parcels.gdb  -> ...\commondata\parcels.gdb
      5  unknown  SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***;AUTHENTICATION_MODE=DBMS

1 document(s), 1 OK, 0 UNSUPPORTED, 7 source(s), 2 missing, 5 unknown, 0 unreadable directory(s)
```

A `.mapx` and a `.pagx` are reported the same way. These are self-test fixtures built from the CIM
spec, because no `.mapx` or `.pagx` saved by Pro was kept for this repository:

```
$ python cimscan.py Zoning.mapx
== Zoning.mapx  [OK]
   MISSING  Zoning Review > Parcels            Parcels                  DATABASE=..\commondata\parcels.gdb
   unknown  Zoning Review > Owner Lookup       GIS.Owners               ENCRYPTED_PASSWORD=***REDACTED***;ENCRYPTED_PASSWORD_UTF8=***REDACTED***;SERVER=dbhost1;...
```

The standalone table is the part that is easy to lose. A `.mapx` holds it in
`standaloneTableDefinitions`, beside the layers and not inside the map. A reader that walks only
`layerDefinitions` drops it, and prints a clean report with one source missing.

A joined layer is reported by the tables it joins. The CIM specification gives
`CIMRelQueryTableDataConnection` a `sourceTable` and a `destinationTable`, each a data connection
of its own
([Esri cim-spec](https://github.com/Esri/cim-spec/blob/main/docs/v3/CIMVectorLayers.md#cimrelquerytabledataconnection)).
The join object holds no workspace itself. Reading only the first connection printed the layer as
`(no workspace)` and hid the server behind it, so a `--filter` for the host you were retiring found
nothing and the scan still exited 0. Each nested table is now its own row under the layer's name:

```
$ python cimscan.py Joined.lyrx --filter olddb
== Joined.lyrx  [OK]
   unknown  (no map) > Parcels joined          GIS.Owners               SERVER=olddb;INSTANCE=sde:sqlserver:olddb;DATABASE=warehouse1
   unknown  (no map) > Parcels joined          GIS.Parcels              SERVER=olddb;INSTANCE=sde:sqlserver:olddb;DATABASE=warehouse1

workspaces: 2 source(s) across 1 workspace(s)
      2  unknown  SERVER=olddb;INSTANCE=sde:sqlserver:olddb;DATABASE=warehouse1

1 document(s), 1 OK, 0 UNSUPPORTED, 2 source(s), 0 missing, 2 unknown, 0 unreadable directory(s)
```

A plan row names the resolved path as well as the workspace string. Two projects both saying
`DATABASE=..\commondata\parcels.gdb` mean two different folders, so they stay two rows. Keying the
row on the text alone let a geodatabase that was gone hide behind a row reading `present`.

## What is in a project

`--contents` adds one row for each thing you would open Pro to look for:

```
   layout      Sheet
   text        Sheet > Grp > Credit: Drawn by Example
   text        Sheet > Note  [hidden]: Hidden note
   map         Map
   layer       Map > Hidden group  [hidden]
   layer       Map > Hidden group > InGroup  [hidden by a group]
   layer       Map > Off  [hidden]
   layer       Map > Shown
   query       Map > Shown: S = 'x'
   saved query Map > Shown > Q2: S = 'y'
```

`query` is the definition query in use, and `saved query` is one that is stored and not in use. `sql`
is the statement of a query layer. A layer that is on inside a group that is off is
`hidden by a group`. The rows above come from an `.aprx` that ArcGIS Pro saved for this test.

With `--filter`, only the rows that hold the text are shown, and a document with such a row is shown
too. `--json` carries the rows as `contents`. Queries and text pass through the same redaction as a
connection string. It errs toward hiding, so a query on a field with `KEY` or `PASS` in its name can
lose its value.

These are not listed: the sublayers of a map service or of a subtype group layer, text in a map's
graphics layer or annotation, text of a legend or table frame, and a layer that its scale range
hides. A row says what the document stores and changes no exit code.

## A geodatabase that lost a feature class

A folder check cannot see a dropped feature class. The `.gdb` folder is still there, so the layer
read `present` and the report said everything was fine. A file geodatabase that is there is now
asked one more question: does it still list the dataset? `cimscan` reads the first table of the
folder, `a00000001.gdbtable`, which the open file geodatabase format description calls
`GDB_SystemCatalog` and describes as "a list of tables (including itself, other reserved tables
and user tables)" ([FGDB-Spec](https://github.com/rouault/dump_gdbtable/wiki/FGDB-Spec)). It
looks for the dataset name there as a length byte and the characters. A name that is not listed
reads `MISSING`:

```
$ python cimscan.py Dropped.lyrx
== Dropped.lyrx  [OK]
   present  (no map) > Parcels                 Parcels                  DATABASE=parcels.gdb
   MISSING  (no map) > Roads                   Roads                    DATABASE=parcels.gdb

workspaces: 2 source(s) across 2 workspace(s)
      1  MISSING  DATABASE=parcels.gdb  -> <folder>\parcels.gdb
      1  present  DATABASE=parcels.gdb  -> <folder>\parcels.gdb

1 document(s), 1 OK, 0 UNSUPPORTED, 2 source(s), 1 missing, 0 unknown, 0 unreadable directory(s)
```

`<folder>` stands for the absolute path of the folder the command ran in. The tool prints that path
in full. The two layers share a workspace string and have two verdicts, so they are two plan rows. The
catalog check answers `unknown`, not `MISSING`, whenever it cannot be sure: the folder holds no
catalog, the catalog does not list itself, or the name is not ASCII. The format description marks
the string encoding as uncertain ("UTF-8 ?") and says a header flag selects UTF-8 or UTF-16, so
both are tried. I checked the layout on a geodatabase written by GDAL's OpenFileGDB driver, where
`Parcels` and `Roads` were found and a name that was never created was not. I had no geodatabase
written by ArcGIS Pro to test against. The self-test builds its catalogs from synthetic bytes
that follow the description. The description also says the catalog "might" hold deleted rows, so a
feature class dropped a moment ago can still read `present`. The check never reads `MISSING` for
a name that the catalog lists.

## What it refuses

It refuses to report an unreadable document as a clean one. A document whose container will not
open, whose parts will not parse, that holds no CIM parts at all, or whose root object, or every zipped part, names no CIM
type, is marked `UNSUPPORTED`, counted separately, and drives the exit code to 1. So is a document
with a layer reference that names a part the document does not contain, as in a damaged project: the
note names the reference, because the layers behind it were not read.

```
$ python cimscan.py mixed
== mixed\Settings.lyrx  [UNSUPPORTED]
   ! the root object is not a CIM document
   (no data sources read)

== mixed\Truncated.aprx  [UNSUPPORTED]
   ! could not open: File is not a zip file
   (no data sources read)

== mixed\Zero.lyrx  [UNSUPPORTED]
   ! part Zero.lyrx did not parse: empty CIM part
   (no data sources read)
```

The first one is the quiet case. A file that is valid JSON and is not a CIM document parses without
an error and holds no layers, so a scanner that trusts the parse reports it as a document with
nothing to worry about. `--diff` makes the same check on both documents. Two settings files used to
compare equal and print `no semantic difference`; now they exit 1 and name the file.

This is the whole point. A scanner that returns zero sources for a file it could not open reports
the project as having nothing to worry about, which is the one answer that is certainly wrong. A
document with one bad part is `UNSUPPORTED` too, even though the other parts were read, because the
sources listed are then a floor and not the whole truth.

It refuses to walk past a folder it could not read, for the same reason. `os.walk` reports a
directory it cannot list by calling `onerror`, and does nothing at all when no `onerror` is passed.
Two sibling folders each holding a `proj.aprx` reported `2 document(s)`; with read denied on one of
them the same scan reported `1 document(s)` and exited on the documents it did find. A folder that
is off limits and a folder that is empty read the same. Both are now named, counted in the footer,
and drive the exit code to 1:

```
!! cannot list projects\archive: Access is denied
1 document(s), 1 OK, 0 UNSUPPORTED, 2 source(s), 0 missing, 2 unknown, 1 unreadable directory(s)
```

`--json` carries the same list under `unreadable_directories`, so the two output modes cannot
disagree about what the scan covered. The documents inside such a folder were never opened, so
nothing is claimed about them: the count says only how much of the tree the report does not cover.

It also refuses to print a secret. An `.sde` connection string saved with a stored credential holds
`PASSWORD=` or `ENCRYPTED_PASSWORD=` in clear text inside the document. Any property whose name
contains `PASS`, `PW`, `TOKEN`, `SECRET`, `KEY`, `CRED`, `SIG`, `SESSION`, `AUTH`, `BEARER`
or `COOKIE` loses its whole value before the record is built, so the text report, the `--json` output and the
`--diff` output are all covered by one guard instead of three. The rules are:

- The string splits into properties on `;`, except inside a quoted value. A secret property loses
  everything up to the next property, so a password holding `&` or `?` goes whole.
- A chunk with no `=` right after a secret property is the rest of a password that held a `;`, and
  goes too.
- In every other property, a `name=value` pair with a secret name is redacted wherever it sits: in
  the query string of a `URL=` property, or inside `CUSTOMPARAMETERS=token=...`. The other query
  parameters and the key are kept.
- A password in URL userinfo (`scheme://user:password@host`) is redacted and the user kept. The
  password runs to the last `@` before the path, so one that holds `@` goes whole.
- The match is on a substring and errs toward hiding. A harmless `KEYFILE` loses its value too. The
  word `AUTHENTICATION` is the one exception, because `AUTHENTICATION_MODE=DBMS` is an `.sde`
  property that holds no secret. `?auth=`, `?cookie=` and `?creds=` in a service URL are redacted.
- The resolved `path` field gets the same treatment, so a secret in a `DATABASE=` URL does not
  reach it.
- A URL of any scheme is never treated as a folder, so its userinfo cannot reach the `path` field.

Redacting the workspace and the path also means a scan of a shared drive can be committed or pasted into a
ticket. This is a real scan of two layers that hold a token and a password with an ampersand:

```
$ python cimscan.py Secrets.lyrx
== Secrets.lyrx  [OK]
   unknown  (no map) > Svc                     x                        URL=https://h/x/FeatureServer?token=***REDACTED***&f=json
   unknown  (no map) > Db                      y                        SERVER=a;DATABASE=b;PASSWORD=***REDACTED***;USER=u
```

## Split workspaces

A repoint script rewrites the connection of each layer. For a layer in a feature dataset it can
change the feature class name or the connection string and leave the feature dataset name behind.
The layer then names two databases. The idea for this check came from a repoint that left such
layers behind. I did not reproduce the fault in Pro, and no Esri page says what Pro does with such a
layer, so this tool only reports the disagreement and claims nothing about how Pro reacts.

What the Esri documentation says, and what the check rests on:

- A layer in a feature dataset has a `CIMFeatureDatasetDataConnection`. The specification lists a
  `featureDataset` string member on it
  ([Esri cim-spec](https://github.com/Esri/cim-spec/blob/main/docs/v3/CIMVectorLayers.md#cimfeaturedatasetdataconnection))
  and does not say which class it extends. This tool reads `workspaceConnectionString` and
  `dataset` from it as it does from any other connection.
  The connection holds one workspace string. A second workspace is not a member of it, so a split
  cannot be a second connection string.
- In an enterprise geodatabase, the `dataset` of a layer is a qualified name. Esri's sample reads
  `'dataset': 'TestDB.USER.RangerStations'` beside `'database': 'TestDB'`
  ([Updating and fixing data sources](https://doc.esri.com/en/arcgis-pro/latest/arcpy/mapping/updatingandfixingdatasources.html)).
- The same page says that `updateConnectionProperties` "will automatically handle feature
  datasets", and its CIM examples set `dc.featureDataset` by hand when a script edits the CIM.
  A script that edits the CIM is the script that can leave one name behind.

So a split is two names that disagree, and `cimscan` reports two kinds, each as a line under the
layer and as a `split` list on the source in `--json`:

```
$ python cimscan.py Hydrants.lyrx
== Hydrants.lyrx  [OK]
   unknown  (no map) > Hydrants                warehouse1.GIS.Hydrants  SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DBCLIENT=sqlserver;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***
   ! split workspace: dataset warehouse1.GIS.Hydrants and feature dataset olddb.GIS.Water name different workspaces
   ! split workspace: feature dataset olddb.GIS.Water is qualified for database olddb, but the connection names database warehouse1
   unknown  (no map) > Mains                   warehouse1.GIS.Mains     SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DBCLIENT=sqlserver;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***

workspaces: 2 source(s) across 1 workspace(s)
      2  unknown  SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DBCLIENT=sqlserver;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***

split workspaces: 2 finding(s). The names of a layer disagree about where its data lives.

1 document(s), 1 OK, 0 UNSUPPORTED, 2 source(s), 0 missing, 2 unknown, 0 unreadable directory(s)
```

1. The `dataset` and the `featureDataset` are both qualified, and the parts they both carry differ.
   Names are compared from the right, so `GIS.Water` and `warehouse1.GIS.Hydrants` agree on the
   owner and are not a finding. Two different owners are reported as a split. I found no Esri page
   that states this rule, so it is this tool's judgement and not a documented fact.
2. On a SQL Server connection (`DBCLIENT=sqlserver`, or an `INSTANCE` starting `sde:sqlserver`), a
   name with a database part names a database other than the `DATABASE` property. This is the
   case where the repoint changed the connection and left the names.

Neither finding can be made from an unqualified name, because a name with no `.` names no owner and
no database. A clean split result therefore proves nothing for such a layer, and the report says
so instead of staying silent. The same holds when one name carries a database part and the other
does not, as in `warehouse2.GIS.Hydrants` beside `GIS.Water`: the owners can be compared but the
feature dataset's database cannot. A layer on a remote workspace whose `dataset` or `featureDataset`
is unqualified, or qualified to a different depth, is counted on a `split check:` line, and `--json` carries `splitUnchecked` on the
source and `split_unchecked_sources` in total:

```
$ python cimscan.py Unq.lyrx
== Unq.lyrx  [OK]
   unknown  (no map) > Hydrants                Hydrants                 SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DBCLIENT=sqlserver;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***
   unknown  (no map) > Mains                   warehouse1.GIS.Mains     SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DBCLIENT=sqlserver;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***

workspaces: 2 source(s) across 1 workspace(s)
      2  unknown  SERVER=dbhost1;INSTANCE=sde:sqlserver:dbhost1;DBCLIENT=sqlserver;DATABASE=warehouse1;USER=viewer;PASSWORD=***REDACTED***

split check: 1 feature dataset layer(s) had unqualified or unequally qualified names and could not be compared, which is not the same as clean.

1 document(s), 1 OK, 0 UNSUPPORTED, 2 source(s), 0 missing, 2 unknown, 0 unreadable directory(s)
```

A file or folder workspace is never checked and never counted, because a shapefile or CAD name
holds a `.` for another reason. A string that is neither a remote connection nor an `.sde` file
is skipped. A layer with a `dataset` and no `featureDataset` is not a feature dataset layer.

A finding is a finding and not a failure: it never changes the exit code, even under `--strict`.
A layer in a remote workspace exits 3 with no flag, only because every remote source is `unknown`.
A split finding and an all-unknown scan therefore share exit 3, so a CI job cannot gate on a split
finding alone and has to read the report or `--json`. The
self-test builds each case from synthetic JSON and XML connections. Five hand-made mutations of
the check (the name comparison, the database comparison, its length guard, the shared-part slice
and the enterprise-connection gate) each failed at least one assertion.

**Save and reopen.** The source of this idea said the broken flag Pro shows is reliable only after a
save and a reopen. I found no sentence saying that in the Esri pages I read (the Layer class, the
ArcGISProject class and Updating and fixing data sources, the last re-read on its current
doc.esri.com address), so `cimscan` does not rely on it and this README does not state it as fact. What is certain is narrower. `cimscan` reads the bytes on
disk, so it sees a project only as it was last saved. Each repoint example on the update page ends
with `saveACopy` or `save`, and a repoint that was never saved is not in the file this tool reads.
Scan after the save, not after the script.

## An .sde on the command line

An `.sde` is not a CIM document. The Create Database Connection tool summary reads "Creates a file
that ArcGIS uses to connect to a database, a cloud data warehouse, or an enterprise geodatabase".
Its `out_name` parameter says "The output file will have the .sde extension", and its output is
"The output database connection file (.sde or .dbconn)"
([Esri documentation](https://pro.arcgis.com/en/pro-app/3.5/tool-reference/data-management/create-database-connection.htm)).
Before this note existed, an `.sde` handed to `cimscan` went to the XML parser and came back as
`part Prod.sde did not parse: not well-formed (invalid token)`. That was true, and it told the
reader nothing about what they had passed in. Now the report names the file type and the tool that
does read it:

```
$ python cimscan.py Prod.sde
== Prod.sde  [UNSUPPORTED]
   ! an .sde is an ArcGIS database connection file, not a CIM document, so cimscan does not open it. To find a stale host in .sde files, use stalehost: https://github.com/uhsear/stalehost
   (no data sources read)

workspaces: 0 source(s) across 0 workspace(s)

1 document(s), 0 OK, 1 UNSUPPORTED, 0 source(s), 0 missing, 0 unknown, 0 unreadable directory(s)
```

The status, the count and the exit code are the ones the old message had: `UNSUPPORTED`, and exit 1.
`--json` carries the same text in `notes`, and `--diff` prints it for whichever `.sde` comes first:

```
$ python cimscan.py --diff Prod.sde Prod.sde
error: Prod.sde is UNSUPPORTED: an .sde is an ArcGIS database connection file, not a CIM document, so cimscan does not open it. To find a stale host in .sde files, use stalehost: https://github.com/uhsear/stalehost
```

The decision is made on the extension, before the file is opened. An `.sde` can hold a saved user
name and password (the same page says the tool saves them "in the connection file" when that box is
checked, which is the default), so no byte of it is read and none can reach the report. The
self-test pins this with an `.sde` that does not exist: it gets the same note as one that does, which
only holds if nothing was opened. A directory walk still ignores `.sde` files, as before. The note
appears only when you name the file yourself, so a folder that holds only `.sde` files prints
`no .aprx, .lyrx, .mapx or .pagx documents under <dir>` and exits 0. Use stalehost for those.

## Packages

A map, project or layer package (`.mpkx`, `.ppkx`, `.lpkx`) or a service definition (`.sd`) can hold
any number of documents. cimscan does not open one. A folder walk lists each package as
`UNSUPPORTED`, with a note that its data sources are not in the report, and the run exits 1. Earlier
versions walked past packages, so a folder of nothing else exited 0. Extract a package, then scan
the extracted folder. The self-test uses empty files with these extensions, not real packages.

## The .lyrx diff

A `.lyrx` is a whole JSON document for one layer, and a real one runs to hundreds of lines. Saving
the same layer again rewrites its uri, so a textual diff reports a change that means nothing. The
diff compares five things, which is what a layer review is about: source, feature dataset,
definition query, renderer field and connection type. A layer is matched by name. Two layers with the same name are
told apart by their order, the second being `Name (#2)`, so a repoint of the first is not lost
behind the second. A joined layer compares by all of its tables.

```
$ python cimscan.py --diff Events_before.lyrx Events_after.lyrx
source repointed: Events
   before: DATABASE=..\events.gdb|Events_2005_2018
   after:  DATABASE=..\events.gdb|Events_2019_2024
definition query changed: Events
   before: COUNTRY = 'A' And YEAR >= 2010
   after:  COUNTRY = 'A' And YEAR >= 2019
renderer field changed: Events
   before: FATALITIES
   after:  EVENTS

3 change(s)
```

A document whose layer list names a part that does not exist is damaged. `--diff` still sweeps
the layers no root names and reports what it finds, then prints each dangling reference to stderr
and exits 1, as a scan marks the same file `UNSUPPORTED`. A repoint behind a stale list is no
longer reported as `no semantic difference`.

Any stored password in a repointed connection is redacted here too. A `.lyrx` review is exactly
where a credential would otherwise reach a pull request. These files are self-test fixtures.

## Exit codes

0 every document parsed and every directory listed, 1 at least one `UNSUPPORTED` or at least one
directory that could not be listed, 2 the scan path does not exist, 3 a shown source is `unknown`, or
`--strict` was given and a shown source is `MISSING` (exit 1 wins when both hold), 64 usage error. Usage error
covers no root, `--diff` with a folder, and every argument the parser rejects: an unknown flag, a
prefix such as `--ap`, `--diff` without two documents. The parser's own default for these is 2, so
it is overridden and 2 always means a missing path. A root folder that exists and cannot be listed
exits 1, not 2.

## Why not arcpy

`arcpy.mp.ArcGISProject(path).listBrokenDataSources()` does this properly. It understands every
layer type Pro understands, it follows the format when the format changes, and it is written by the
people who own it. If you have a licensed seat and the projects are reachable from it, use arcpy.

The gap is where the projects live. arcpy needs a checked-out Pro licence on the machine running the
script, and that machine is never the file server holding the shared drive. So the inventory does
not get run, or it gets run once by hand on somebody's workstation against a subset. This reads the
CIM bytes directly, which means it runs on the server, in a scheduled task, or in CI, with nothing
installed. It knows less than arcpy does. It runs where arcpy cannot.

A search of GitHub for `lyrx` finds converters, not checkers:
[lyrx2sld](https://github.com/camptocamp/lyrx2sld),
[lyrxtoqml](https://github.com/arc2qgis/lyrxtoqml) and
[geostyler-lyrx-parser](https://github.com/geostyler/geostyler-lyrx-parser) read a `.lyrx` to
translate its styling for GeoServer, QGIS or GeoStyler. They do not report where a layer's data
lives, and they do not read an `.aprx`. A search for a broken-data-source checker for `.aprx` files
found nothing, which says only that the search found nothing. The one `.aprx` reader the search
turned up, [aprx-tree-view](https://github.com/fpolia21/aprx-tree-view), converts a project into an
HTML mind map. It reads a project; it does not check where its layers point.

Two format facts cost more time than anything else here, and both are pinned by assertions:

- An `.aprx` is a ZIP archive of CIM parts. ArcGIS Pro 3.6.0 writes them as **JSON** (`map/map.json`,
  `Map/<id>.json`, `Index.json`, `GISProject.json`, plus one `DocumentInfo.xml`), as a Blank.aprx
  saved by that version shows. Older projects and the main self-test fixture hold CIM **XML**
  parts. A `.lyrx` is bare CIM **JSON** on disk and is not zipped at all. Code that handles one
  fails silently on the other. The serialisations describe the same object model, and the member
  names differ only in case, so
  `cimscan` lower-cases every member name and reads both with one extractor. The case is not
  predictable on either side: a saved `.lyrx` can spell the layer uri `"uRI"`, and the fixtures do.
  The CIM specification describes the JSON side
  ([Esri cim-spec](https://github.com/Esri/cim-spec)); the XML parts are not covered by it, so
  that half is read from saved files. The self-test scans both layouts: an XML-part `.aprx` and a
  JSON-part `.aprx` built to Pro 3.6's part names with synthetic content.
- One zip can hold `Map/<name>.xml` and `map/<name>.xml`, the same folder spelled two ways, with one
  map part referencing layers under both spellings. The self-test fixture does that. A
  case-sensitive lookup drops those layers and still prints a clean-looking report, which is worse
  than an error.

## Limits

- It reports what the document says, not what the database contains. A path that exists may still
  hold a table that was dropped last week.
- Layer types it has no rule for are reported by their connection type with whatever workspace and
  dataset members they carry. It does not pretend to know every CIM class Pro supports.
- `.mapx` and `.pagx` are read as CIM JSON like a `.lyrx`. A `.mapx` names its map `mapDefinition`
  and a `.pagx` names its layout `layoutDefinition`, both singular. Both keep their standalone tables
  in `standaloneTableDefinitions`. All three members are read, so a layer reports the map that holds
  it and a standalone table is not dropped. A layout element that carries its own source, instead of
  framing a map, is not specially handled.
- The diff compares source, feature dataset, definition query, renderer field and connection type. It says nothing
  about symbology, labelling, pop-ups or scale ranges. It ignores group nesting: a layer moved from
  one group to another is not a change.
- It never writes to a document and never repairs one. Repointing a broken layer is
  `updateConnectionProperties`, which needs arcpy.
- XML is parsed with the standard library's `ElementTree`. It does not fetch external entities, but
  a deliberately malicious document can still cost memory through nested internal entities. Scan
  trees of ordinary files you own: a document that is a FIFO or a device would block the read, and a
  huge or zip-bomb document is read fully into memory. Neither is guarded against.
- A plain scan exits 3 when any shown source is `unknown`, because every remote database layer is
  `unknown` and exit 0 would call it clean. A scan whose sources are all `MISSING` exits 0, because
  exit 1 means only that something could not be read. `--strict` adds `MISSING` to the exit 3 cases.
- An unreadable directory is reported once, by the path the walk was refused. Its subfolders are
  never reached, so one line can stand for a whole branch of the tree.
- Symlinked folders are never descended, and the footer does not count them.
- A folder with no documents exits 0. In text mode it prints one sentence. With `--json` it prints
  a payload with an empty document list. Either way a scheduled job pointed at an empty or
  unmounted share exits 0, so check the document count.
- Row counts, field lists and spatial references are out of scope. This answers "what does it point
  at", not "what is in it".
- Only `.sde` is named, and only when you name the file yourself. A tree walk never reports `.sde`
  files. A missing `.sde` named on the command line exits 2 with `no such path`, not the `.sde`
  note. The extension match is on the final extension only, so `Prod.sde.` or `Prod.sde::$DATA`,
  which Windows resolves to an `.sde`, is not recognised. The same Esri page gives "`.sde` or
  `.dbconn`" as the output of the Python tool, so `.dbconn` is a second connection file type.
  `cimscan` has no rule for it and stalehost is not documented to read it, so a `.dbconn` named on
  the command line gets the old parse error rather than a pointer that might be wrong.
- The split check reads one connection at a time. It does not compare a network layer with the
  layers built on it, because the CIM specification pages for the network layer types list
  only the paths of their error and dirty-area layers, not their member layers. A feature dataset that two layers of a map read from two databases, each
  with consistent names, is not reported.
- The database comparison also runs on layers that have no feature dataset, so a split line does not
  always mean a feature dataset layer.
- Bracket-quoted name parts are not unquoted before comparison; Pro was not seen to write them, so
  `[wh1].dbo.FD` against `wh1` gives a false split finding.
- Two dataset names that are both `owner.name` with no database part, such as `GIS.Hydrants` and
  `GIS.Water`, are compared on the owner alone and give no split line.
- The split check assumes `featureDataset` is written as a qualified name when `dataset` is. The
  specification says only "Feature dataset" and types it as a string, and no saved file with a
  feature dataset was available here. When either name is unqualified the layer is counted on the
  `split check:` line and not compared, so a split in it is missed. A repoint that rewrites only
  the database part of a name and leaves an unqualified `featureDataset` behind is not reported.
- The database comparison runs on SQL Server connections only. An Oracle or PostgreSQL connection
  gets the owner comparison between the two names and nothing else. When only the owner differs
  inside one database, for example `warehouse1.GIS.Hydrants` against `warehouse1.DBO.Water`, the
  line still reads "name different workspaces", which is loose wording for an owner difference.
- Only the first connection object of a layer is read, plus the tables nested inside it when it is a
  join. A relate to another table is not followed. A layer with no connection anywhere under it is
  skipped without a note. A layer nested more than 64 levels deep is dropped without a note.
- A zip with two members of one name keeps only the last of them.
- A file named exactly `.sde`, with no name before the dot, is not recognised as a connection file
  and gets the XML or JSON parse error.
- A folder of `.sde` files exits 0 with the "no documents" sentence, so use stalehost for those.
- Two keys in one JSON object that differ only in case are merged and the last one wins.
- Only UTF-8 CIM JSON is read, and a UTF-16 or Latin-1 file is reported `UNSUPPORTED` with the
  decoder's message.
- A layer whose `dataConnection` is a JSON array instead of an object is skipped without a note, and
  the document reports `OK` with no sources.
- A drive-relative workspace such as `C:parcels.gdb` is checked against the current directory on
  that drive of the scanning host, so the verdict depends on where the scan runs.
- A credential written as the whole user part of a URL, such as `https://abc123@host`, prints as
  stored, because only `user:password@` is recognised.
- A quoted `DATABASE=` value in a file geodatabase workspace is not unquoted. The path keeps its
  quote marks, is resolved against the document folder and reads `MISSING`.
- Redaction time is cubic on one long string full of key markers: `DATABASE=C:/` followed by
  `passkey` repeated to 2000 characters took 5.9 s, and 4000 characters took 46.5 s, on Windows.
- No exit code reports a split finding. Gate on `split` and `splitUnchecked` in `--json`.
- Whether Pro marks a layer broken only after a save and reopen is not in Esri documentation, so
  cimscan does not rely on it. Scan after the save.
- A secret key name with a tab or other whitespace before the `=`, an unencoded `/` or `;` in a URL
  password, and a secret under a name that is not on the denylist, such as a `code=` query parameter or a
  `SAS=` signature, print as stored. A `#` inside a token value ends the redacted value, so
  the text after it prints. A password that follows a line break in the connection string and holds
  `&` or `?` is redacted only up to that character.
- The text report prints each control, bidi (U+202A-U+202E, U+2066-U+2069) and zero-width
  (U+200B-U+200D, U+FEFF) character of a name as `?`, so a hostile document cannot forge report
  lines or send terminal escape codes. `--json` keeps the characters, escaped.
- Two layer parts that carry the same `uri` in one `.lyrx` overwrite each other, and the last one
  is read.
- Several behaviours here have no vendor citation: that a scheduled task does not see a user's
  mapped drives, that a stat on a UNC path contacts the host, and the owner rule of a qualified
  feature dataset name. They come from running the tool, not from a Microsoft or Esri page. The
  `os.walk` `onerror` behaviour is documented by Python.
- A password that holds `;` is redacted to the next known connection property. `PASSWORD=ab;c=SECRETPART;SERVER=h`
  loses `c=SECRETPART`, because a chunk whose key is not a property name the tool knows (`SERVER`,
  `INSTANCE`, `DATABASE`, `USER`, `AUTHENTICATION_MODE`, `DBCLIENT`, `VERSION` and a few more) is
  taken for the rest of the password. The price is that an unlisted property written straight after
  a password is redacted with it.
- A UNC name in the `\\host@SSL\share` WebDAV form can make Windows contact that host over HTTPS
  when `--check-network` or `--apply` is given, if the WebClient service is running. The tool itself
  opens no socket. I could not confirm this here, because the service is stopped on the test host
  and a local `http.server` stub received no request. A reserved Windows device name such as `CON` in a relative workspace is statted
  without any flag and can read as present or block. Scan only documents you trust.
- An XML document with an undefined entity puts the entity name from the file into the
  `UNSUPPORTED` note.
- An `.aprx` with no layers reports `OK` with no sources, the same as one whose layer types the tool
  does not recognise.
- A workspace string is a remote database, not a folder, when it carries `SERVER`, `INSTANCE`,
  `DBCLIENT` or `DB_CONNECTION_PROPERTIES`. A string with only a `DATABASE` property is still treated as a folder path and
  reported `MISSING`, unless the value is a URL of any scheme or names an `.sde` connection file,
  which read `unknown`. A workspace that names an `.sde` file, with no `SERVER` or `INSTANCE`
  property, is read as an enterprise connection. The file is never opened, so the layer reads
  `unknown` and exits 3 whether or not the file is there, and its dataset and feature dataset names
  are compared like a server's. The database comparison needs `DBCLIENT` or `INSTANCE`, which such
  a string lacks, so only the name-to-name finding applies. The
  property names Pro writes for each database platform are not listed in Esri's documentation, so
  that list is read from saved files and could not be checked offline.
- A drive letter mapped to a network share is treated as a local path and statted even without
  `--check-network`, because a drive letter does not look like a network path to this tool.
- A scan whose root is a UNC share reports every relative workspace as `unknown` unless
  `--check-network` is passed, because the resolved path is itself a UNC path.
- On a case-sensitive Linux filesystem, a workspace path whose case differs from the folder on disk
  is reported `MISSING` although Windows would find it. A Windows-rooted path with no drive, such as
  `\data\x.gdb`, is statted as `/data/x.gdb` on Linux, so that verdict differs by host. On
  Windows it is statted against the current drive on Python 3.12 and earlier, and against the
  document's drive on 3.13, because `os.path.isabs` changed in 3.13.
- For a folder-based workspace such as a shapefile or CSV folder, only the folder is checked. A
  deleted dataset file inside an existing folder is reported `present`. Only a `.gdb` folder is
  asked about its dataset. A catalog row dropped a moment ago can still read `present`, a name that
  is not ASCII reads `unknown`, and I tested the catalog layout on one GDAL-written geodatabase and
  not on one written by ArcGIS Pro.
- A service layer keeps its URL in a nested `serverConnection`, so its row shows `(no dataset)`:
  `objectName` is not read from the outer connection. The outer connection's own `MapServer` URL is
  dropped, so only the inner server URL shows and `--filter MapServer` does not find it.
- `--diff` exits 0 whether or not it prints a change, so read its output or use `--json`. Only a
  damaged or unreadable input gives exit 1.
- A secret under `PSW=`, written as `password:value`, or written as `//user:pw@host` prints as stored.
- A dangling layer reference prints in the `UNSUPPORTED` note as stored, without redaction, as the
  dataset, layer and map fields do.
- A filtered scan hides an `[OK]` document that matched nothing. A `--filter` match also reads the
  resolved path, so a document stored in a folder whose name holds the filter text matches on every
  relative workspace.
- A directory walk ignores `.sde` files and exits 0 on a folder that holds only `.sde` files. The
  `.sde` note appears only when the file is named on the command line. `Prod.sde` with a trailing
  space or dot is not recognised, and a directory whose own name ends in `.sde` is walked as a
  folder and gets no note. With `--diff`, the note is printed for the first `.sde` argument only.
- Only `.aprx`, `.lyrx`, `.mapx` and `.pagx` are scanned, and only the four package types above are
  reported as not opened. A tree of ArcMap `.mxd`, `.lyr` or `.mpk` files, or `.aptx` templates, prints `no ... documents under <dir>` and exits 0.
- Piping a long report to a program that closes early, such as `head`, can raise `BrokenPipeError`
  with a traceback and exit 1. A short report fits the pipe buffer and does not.
- An unexpected internal error exits 1 with a traceback, the same code as an `UNSUPPORTED`
  document, so a tool crash and a finding about a document look alike.
- Redaction is a denylist of key-name fragments, the eleven listed above. A secret stored under a name
  with none of them prints as stored. I found no list of the keys Esri writes into a workspace
  connection string, so the list cannot be checked against one. An `Authorization: Bearer ...`
  header written with a colon has no `=` and is not redacted. An unquoted password that holds both a
  `;` and an `=` leaks the part after the `=`, because that part reads as a property of its own.
- Redaction does not cover `SAS=`, `jwt=` or `ticket=`, a percent-encoded `token%3D`, a token in a URL path segment, or a key
  holding a non-word character such as `DB$PASSWORD=ab&tail`, where the text after `&` prints.
- A workspace written in the NT namespace, as `\??\UNC\host\share`, counts as a network path on
  every Python version, as do `\\?\UNC\host\share` and `\\host@SSL\share`. Each reads `unknown` and
  is statted only with `--check-network` or `--apply`. The self-test pins the NT namespace
  spelling with an injected stat that records no call.
- `--apply` writes nothing. It only authorises the one outbound stat, so the name does not mean a
  destructive step, and no flag of this tool writes a file.
- The mutation claim in "Split workspaces" (five hand-made mutations, each failed by an assertion)
  was a manual run. The four shipped files do not reproduce it.
- A `featureDataset` that is not a JSON string is ignored: it gives no finding and no unchecked
  count.
- A `--filter` that matches no source exits 0 and prints `0 source(s)` in the footer, so a mistyped
  server name gives a green run. Check the count.
- A scan whose sources are all `MISSING` exits 0 unless you pass `--strict`.
- The tool does not print the "scan after the save" advice at run time. It is in this README only.
- A layer that holds its service URL directly on the layer, with no connection object, is not
  seen. It is skipped silently, so `--filter` on its host finds nothing and exit 0 does not prove
  the host is gone. `--diff` likewise reports no difference when only such a URL changed.
- A drive letter that is mapped to a network share is statted without `--check-network`.
- Redaction covers only the workspace and path fields. The dataset, layer, container, dangling
  reference note, split finding text and definition query print as stored.
- After a secret property, every unlisted property is redacted with it. This hides a real property
  from `--filter` when its name is not on the connection-key list.
- A layer with no `dataConnection` object that cimscan can find, such as a service URL held
  directly on the layer, is skipped with no note in a scan too. A document holding only such layers
  reports `OK` with `(no data sources read)` and exits 0.
- A secret written in JSON form, such as `CONNECTION_PROPERTIES={"token":"..."}`, prints as stored,
  because redaction matches only `NAME=value` pairs. This sits beside `code=`
  above.
- No Esri sentence says that the Pro broken flag is reliable only after a save and reopen, so this
  README does not state it. Scan after the save.
- Only the workspace string and the resolved path are redacted. The dataset, layer, map and
  connection-type fields print as stored, so a dataset that is itself a URL with a token would show
  the token.
- The text report counts the layers whose names could not be compared but does not name them. Run
  `--json` and read `splitUnchecked` on each source.
- A layer in a file geodatabase feature dataset is never compared and never counted, so silence for
  such a layer is not a clean verdict.
- Two layers that name the same feature dataset but carry different connection strings are not
  compared with each other.
- A name with more than three parts, such as a linked-server name, is compared on its first part and
  can give a false split finding.
- On Oracle and PostgreSQL, names that agree with each other but not with the connection are not
  reported.
- Redaction time grows quickly with one very long connection string that has no `;`, `&`, `?`, `#`
  or space in it. A value of several kilobytes can stall a scan. Real connection strings are under
  1 KB.
- A path with a NUL character reads `MISSING`, not `unknown`. A folder name that holds `=` and no
  `DATABASE` property is read as a property string and reads `unknown`. A rooted path with one
  leading backslash resolves against the current drive and, on Windows, reads `MISSING` when it is absent.
- `--diff` reports no change for a password change alone, because a stored password is redacted
  before the two sides are compared.
- Python 3.9 is the stated floor. The self-test ran green on 3.9.25, 3.10.20, 3.12.10 and 3.13.2 on
  Windows, each at 371 assertions. The workflow in `.github/workflows/ci.yml` runs it on Windows and
  Ubuntu for every push. An earlier version, at 361 assertions, also passed on the stock `arcgispro-py3` environment of
  ArcGIS Pro (Python 3.13.7) and on two conda clones of it, with and without `PYTHONNOUSERSITE=1`.
- Branch coverage on Windows is 99 percent of 1710 statements and 412 branches. The two missed lines
  are the POSIX branch described next. Coverage on Linux was not measured again for this version.
  `_deny_read`, the self-test helper that makes a folder unlistable, has an `icacls` branch for
  Windows and a `chmod` branch for POSIX. Windows never runs the `chmod` lines and Linux
  never runs the `icacls` ones.
- The self-test writes temporary fixtures to the system temp folder, and runs `icacls` or `chmod`
  on its own temporary folder. It touches no other data. A scan writes nothing: an audit hook
  over `--json`, `--apply`, `--check-network` and `--diff` runs recorded no write open, no
  subprocess and no socket. That hook run was ad hoc and is not part of the shipped self-test.
  Killing the self-test mid-run, for example with `taskkill`, can leave a
  locked `cimscan-test-*` folder in the temp directory.
- cimscan reads the saved file, so a repoint that was never saved is invisible to it. Scan after
  the save.
- A split finding adds no exit code of its own. A remote layer exits 3 because it is `unknown`,
  whatever the split check says. The `.sde` workspace form (`DATABASE=...x.sde` with no `SERVER` or
  `INSTANCE`) is compared and counted like any enterprise connection.
- `--diff` prints `no semantic difference` for two layers whose data source the tool cannot see,
  such as a service URL held directly on the layer, because both sides give an empty source. The
  scan skips such a layer without a note.
- Opening a UNC or mapped-drive path that a document names makes Windows connect to that host and
  can send NTLM credentials. The mapped-drive probe, a stat of the drive root, runs even without
  `--check-network`, and a disconnected mapped drive can block for the SMB timeout.
- A OneDrive or other cloud-placeholder document is read in full, which makes the sync client
  download it. The tool does not detect placeholders.
- A JSON document nested deeper than the Python recursion limit (900 levels failed here) is
  reported `UNSUPPORTED` with `maximum recursion depth exceeded` and is not parsed.
- A password that itself contains `;SERVER=` or `;USER=` leaks the text after that key, because the
  redaction splits the string on `;`.
- A layer name holding characters the console codepage cannot encode prints as `?`. The scan
  finishes; `--json` written to a file keeps the real name.

## Contributing

Open an issue or pull request on GitHub.

## Author

Built by [Asir Khan](https://www.linkedin.com/in/asir-khan-310317264/).

## License

MIT.

## Related

Other single-file tools in this portfolio that pair with this one:

- [agol-relink](https://github.com/uhsear/agol-relink) - the same dead service URL, hunted across Portal content instead of files on disk
- [gdbxray](https://github.com/uhsear/gdbxray) - what the geodatabase at the end of those data sources actually holds
- [stalehost](https://github.com/uhsear/stalehost) - find the same stale host in files cimscan cannot parse, by matching raw bytes
