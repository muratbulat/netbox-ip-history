<img src="docs/assets/icon.svg" alt="" width="88" align="right">

# NetBox IP History

Historical IP ownership tracking, deleted asset investigation, and backup recovery assistance for NetBox.

[![CI](https://github.com/muratbulat/netbox-ip-history/actions/workflows/ci.yml/badge.svg)](https://github.com/muratbulat/netbox-ip-history/actions/workflows/ci.yml)
[![NetBox compatibility](https://github.com/muratbulat/netbox-ip-history/actions/workflows/netbox-matrix.yml/badge.svg)](https://github.com/muratbulat/netbox-ip-history/actions/workflows/netbox-matrix.yml)
[![PyPI](https://img.shields.io/pypi/v/netbox-ip-history.svg)](https://pypi.org/project/netbox-ip-history/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

![Recovery lookup: the deleted server that held an address on a given date](docs/assets/screenshots/recovery-ip.png)

## Why

NetBox shows what an IP address is assigned to *now*. When a server has been renamed, moved or deleted, the
questions that matter are about the past: which machine had this address last March, what was the VM called
before it was renamed, which addresses did the deleted server use, and what name should we look for in the
backup system? NetBox IP History records every IP address change with the owner as it was at that moment,
keeps a lasting record of every device and virtual machine, and merges history imported from the IPAM used
before NetBox into one timeline.

## Key capabilities

- **Native NetBox integration**: NetBox models, tables, filters, permissions, change logging, light and dark
  themes, and an *IP History* tab on every IP address.
- **Historical IP ownership**: every create, assignment, reassignment, DNS, status and deletion, with the
  device or VM name, interface, MAC address, cluster, VRF and tenant recorded at the time.
- **Persistent asset identity**: devices and virtual machines keep their names over time, identifiers
  (serial numbers, configured custom fields such as a VM UUID) and deletion time and user after they are gone.
- **Bidirectional recovery lookup**: IP address → every asset that held it, and asset name, former name,
  host name, MAC address, serial or UUID → every address it held, optionally at a point in time.
- **Investigation**: current and previous owners, ownership periods, IP reuse, conflict indicators and data
  completeness for one address.
- **Evidence and confidence**: every result says whether it is a confirmed fact, an observation, an inference,
  ambiguous or unknown. Recorded events are never rewritten.
- **History import**: CSV, JSON / JSON Lines and flat XML, with dedicated parsers for GestióIP, phpIPAM,
  Infoblox NIOS and NetBox changelog exports; dry runs, duplicate detection and rollback.
- **Free-text search**: addresses, subnets (CIDR), names, DNS names, MAC addresses and `field:value` queries
  across native and imported history, independent of NetBox's global search.
- **Native NetBox interface**: NetBox tables, panels, layouts, tabs, filter badges and quick search, light and
  dark mode, English and Turkish ([UI architecture](docs/ui-architecture.md)).
- **REST API, CSV and JSON export**, **English and Turkish** user interface
  ([Turkish glossary](docs/localization/tr-glossary.md)).

## Use cases

| Situation | Where to look |
|---|---|
| An address is in an alert or a firewall log from last year: who had it then? | Timeline → Investigation, *Owner at* |
| A VM was renamed and later deleted: what were its names and addresses? | Recovery lookup by any former name, MAC or UUID |
| A server must be restored from backup and only its old IP address is known | Recovery lookup by address and date, copy the name |
| The old IPAM and NetBox disagree about an address | Source Comparison, conflict indicators |

The plugin reports recorded history only. It does not contact hypervisors or backup systems and does not
claim that a backup exists.

## Screenshots

| Investigation | Asset → IP addresses |
|---|---|
| ![Investigation](docs/assets/screenshots/investigation.png) | ![Recovery asset](docs/assets/screenshots/recovery-asset.png) |
| **Timeline and search** | **Dark theme** |
| ![Timeline](docs/assets/screenshots/timeline.png) | ![Dark theme](docs/assets/screenshots/dark-theme.png) |

More in the [screenshot gallery](docs/screenshots.md). All screenshots use fictional demonstration data
created by [`tools/demo/demo_data.py`](tools/demo/demo_data.py).

## History sources

| Source | How it is recorded |
|---|---|
| NetBox | Each IP address change as it happens (with change logging), plus changes already in NetBox's change log |
| Inventory observation | `observe_ip_inventory`: what NetBox shows now for addresses whose state differs from their last event |
| Imported files | Exports from other IPAM / DCIM systems, through *Import History* or `import_ip_history` |

## Installation

The current release is **1.3.2** ([release notes](CHANGELOG.md)). Upgrading from 1.2.0, 1.3.0 or 1.3.1 needs no migration;
upgrading from 1.1.1 runs new migrations: read the [upgrade notes](docs/installation.md#upgrading) first.

```shell
source /opt/netbox/venv/bin/activate
pip install netbox-ip-history==1.3.2
# or from GitHub:
pip install "git+https://github.com/muratbulat/netbox-ip-history.git@v1.3.2"
```

Enable it in `configuration.py`, then migrate and restart:

```python
PLUGINS = ["netbox_ip_history"]
```

```shell
cd /opt/netbox/netbox
python manage.py migrate
sudo systemctl restart netbox netbox-rq
```

[docs/installation.md](docs/installation.md) covers GitHub and offline installation and upgrades;
[docs/configuration.md](docs/configuration.md) lists every setting.

## Usage examples

| Query (Timeline search) | Finds |
|---|---|
| `192.0.2.0/24` | every event in the subnet |
| `PROD-APP-01` | events recorded with that name |
| `00:50:56:9a:00:25` | events of that MAC address |
| `vrf:PROD event:deleted after:2025-01-01` | deletions in a VRF since a date |

Recovery lookup: switch the search to *Recovery lookup* and enter `192.0.2.60` (with a date) or `TEST-APP-02`.
The same data is available from the REST API, for example
`GET /api/plugins/ip-history/recovery/?q=192.0.2.60&at=2025-12-01`.

## Compatibility

| | |
|---|---|
| Declared NetBox range | 4.7.0 – 4.7.99 (`min_version` / `max_version`) |
| Tested in CI | NetBox v4.7.7 (Python 3.14) and v4.7.6 (Python 3.12), PostgreSQL 17, Redis 7 |
| Python | 3.12 or later, as required by NetBox 4.7 |

Other 4.7.x releases are inside the declared range but not tested in CI. See
[docs/compatibility.md](docs/compatibility.md).

## Security and historical data integrity

- Every view, search, export and API endpoint applies NetBox object permissions; values a user may not view
  are not shown, matched or counted ([permissions](docs/permissions.md)).
- Recorded events are not rewritten when assets are renamed or deleted; imports keep their source data and can
  be rolled back; migrations never rewrite history ([data integrity](docs/historical-data-integrity.md)).
- Report vulnerabilities privately through
  [GitHub Security Advisories](https://github.com/muratbulat/netbox-ip-history/security/advisories/new).

## Documentation

- [Installation](docs/installation.md) · [Configuration](docs/configuration.md) ·
  [Compatibility](docs/compatibility.md)
- [User guide](docs/user-guide.md) · [Investigation and recovery lookup](docs/recovery-lookup.md) ·
  [Importing history](docs/history-import.md)
- [Permissions](docs/permissions.md) · [Historical data integrity](docs/historical-data-integrity.md) ·
  [Repairing older history](docs/REPAIR.md)
- [Screenshots and demo data](docs/screenshots.md) · [UI architecture](docs/ui-architecture.md) ·
  [Changelog](CHANGELOG.md)

## Development and testing

```shell
git clone https://github.com/netbox-community/netbox.git ~/netbox   # a 4.7.x tag
pip install -r ~/netbox/requirements.txt -e .
export NETBOX_ROOT=~/netbox/netbox   # with a configuration.py that enables the plugin
just check                           # ruff, tests (throwaway test database), migration drift
```

CI runs linting, the package build and, for each tested NetBox release, a fresh install, the upgrades from
1.1.1 and 1.2.0, migration checks and the full test suite.

## Contributing

Issues and pull requests are welcome. Please include tests for behaviour changes, keep the user interface
native to NetBox, and use documentation addresses (`192.0.2.0/24`, `2001:db8::/32`) and `example.com` names
in examples. Never attach real exports, database dumps, credentials or tokens to issues or pull requests.

## License

Apache-2.0. The project icon (`docs/assets/icon.svg`) is licensed under CC BY 4.0; it is not a NetBox or
NetBox Labs logo and implies no endorsement.
