# Bundled licences and notices

This directory collects the licence statements, copyright notices and attribution
material for the JARs shipped with this lab. Start with the [JAR index](JARS.md).
It covers Ant, Kafka, the NED dependencies and the dependencies in the Telemetry
Plugin API examples, including duplicate JAR copies. It also identifies the
Cisco NED and Telemetry Plugin API implementation artifacts separately.

| Directory/file | Contents |
| --- | --- |
| `ant/` | Apache Ant's original distribution LICENSE and NOTICE, including its additional bundled terms. |
| `kafka/` | Kafka's original distribution LICENSE, NOTICE and complete `licenses/` directory. |
| `nedcom/` | The NED snapshot's dependency-to-licence statement and Apache, Google BSD and Eclipse Distribution licence texts. |
| `telemetry-plugin-api/` | The API snapshot's Apache and LGPL licence texts, also used by its bundled examples. |
| `embedded/` | LICENSE, LICENCE, NOTICE, COPYING, COPYRIGHT, `about.html`, `META-INF/DEPENDENCIES` and licence-directory texts found inside the shipped JARs, including shaded gRPC/Netty and Jackson parser notices. Identical texts are stored once under their SHA-256. |
| [JARS.md](JARS.md) | Every bundled JAR, its licence statement and links to the relevant copied texts. |
| [inventory.json](inventory.json) | JAR hashes, embedded Maven/OSGi licence declarations, and the original source path or JAR entry for each copied document. |

The upstream documents are copied byte-for-byte; nothing here replaces or
changes their terms. Some historical documents use encodings other than UTF-8.
Some distributions describe optional dependencies that are not shipped in this
lab; their original notices are retained intact.

Kafka's distribution summary groups some Jakarta dependencies under older
CDDL/GPL terms. The affected JARs' own LICENSE/NOTICE and Maven declarations state
EDL/BSD or EPL/GPL with Classpath Exception terms. The index follows that
component-specific evidence and keeps the original distribution summary as well.
Likewise, alternative licences and bundled-code exceptions remain in the copied
texts; the short index labels do not remove them.

The Cisco NED implementation JARs (`nedcom.jar`, `iosxr.jar` and `iosxr-ns.jar`)
and the prebuilt `ned-telemetry-plugin-api-1.0.jar` are inventoried so that every
shipped JAR is accounted for. The snapshots supply no standalone redistribution
licence for those Cisco implementations. The third-party licence texts do not
grant rights to them. Trimmed public exports retain this complete authoring-bundle
collection, including notices for API example dependencies no longer exported.
The two `nedcom-gnmi-api.jar` / `nedcom-gnoi-api.jar` generated protocol APIs
are covered by the Apache statement in the NED's dependency README.

This is a collection for the shipped Java dependencies, not a licence for the
whole lab. Other source/model/protocol headers remain in their original files;
see [release/NOTICES.md](../release/NOTICES.md) for broader provenance. Python
packages installed by pip and the prerequisite NSO/JDK installations are not
redistributed here.

## Maintenance

From the lab root, check coverage and byte-for-byte correspondence offline:

```bash
python3 release/licences.py --check
```

After replacing a vendor snapshot, review its licence changes and update the
classifications in `release/licences.py` if needed. Then regenerate and review:

```bash
python3 release/licences.py --write
python3 release/licences.py --check
```

Regeneration reads only bundled files; it never downloads licences or changes
vendor JARs. An unclassified JAR stops collection. The release builder checks
the collection and includes this entire directory in new archives.
