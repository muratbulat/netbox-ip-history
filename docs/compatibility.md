# Compatibility

Declared range: NetBox 4.7.0 to 4.7.99 (`min_version` / `max_version` in the plugin configuration).

Tested in CI (`.github/workflows/netbox-matrix.yml`), each with PostgreSQL 17 and Redis 7:

| NetBox | Python |
| ------ | ------ |
| v4.7.7 | 3.14   |
| v4.7.6 | 3.12   |

Each lane builds the wheel, installs it into NetBox, and checks fresh migration, migration drift,
the upgrades from the released v1.1.1, v1.2.0 and v1.3.1, and the full test suite.

Other 4.7.x patch releases are inside the declared range but are not tested in CI. The CI matrix is
the two latest stable NetBox tags and is updated when a new stable tag appears.
