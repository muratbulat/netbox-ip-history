# Installation

The current release is **1.3.2**. Upgrading from 1.1.1 or earlier: read [Upgrading](#upgrading) first.

Installing takes three steps: install the package into NetBox's virtual environment (from
PyPI, GitHub or an offline copy), enable it in `configuration.py`, then migrate and restart.
The examples assume NetBox lives in `/opt/netbox`; run them as the user that owns it.

## 1. Install the package

### From PyPI (recommended)

```shell
source /opt/netbox/venv/bin/activate
pip install netbox-ip-history
echo netbox-ip-history >> /opt/netbox/local_requirements.txt
```

Adding the plugin to `local_requirements.txt` makes NetBox's own `upgrade.sh` reinstall it
whenever NetBox is upgraded. Pin a version (`netbox-ip-history==1.3.2`) if you want upgrades
to be deliberate.

### From GitHub

Install a release tag (or a branch such as `dev` to test unreleased changes):

```shell
source /opt/netbox/venv/bin/activate
pip install "git+https://github.com/muratbulat/netbox-ip-history.git@v1.3.2"
echo "netbox-ip-history @ git+https://github.com/muratbulat/netbox-ip-history.git@v1.3.2" \
    >> /opt/netbox/local_requirements.txt
```

Or from a clone, for example to review the code first:

```shell
git clone --branch v1.3.2 https://github.com/muratbulat/netbox-ip-history.git
source /opt/netbox/venv/bin/activate
pip install ./netbox-ip-history
```

### Offline (no internet access on the NetBox host)

The plugin is a single pure-Python wheel with no dependencies of its own, so one file is
enough. On a machine with internet access:

```shell
pip download netbox-ip-history==1.3.2 --no-deps --only-binary=:all: -d netbox-ip-history-pkg
sha256sum netbox-ip-history-pkg/*.whl   # optionally compare with the hash on pypi.org
```

Copy `netbox_ip_history-1.3.2-py3-none-any.whl` to the NetBox host (e.g. into
`/opt/netbox/plugins/`) and install it without contacting an index:

```shell
source /opt/netbox/venv/bin/activate
pip install --no-index --no-deps /opt/netbox/plugins/netbox_ip_history-1.3.2-py3-none-any.whl
echo /opt/netbox/plugins/netbox_ip_history-1.3.2-py3-none-any.whl >> /opt/netbox/local_requirements.txt
```

Referencing the wheel file in `local_requirements.txt` lets `upgrade.sh` reinstall it without
network access.

## 2. Enable the plugin

In `configuration.py`:

```python
PLUGINS = ["netbox_ip_history"]
```

Every setting is optional; see [configuration.md](configuration.md).

## 3. Migrate and restart

Apply the migrations, then restart NetBox and its worker (background imports run on the
NetBox RQ worker):

```shell
source /opt/netbox/venv/bin/activate
cd /opt/netbox/netbox
python manage.py migrate
sudo systemctl restart netbox netbox-rq
```

`migrate` also records any IP address changes already in NetBox's change log that the plugin
hasn't seen yet (for example, history from before installation) and adds them to global
search, so no `reindex` is needed. It also records the asset records (names, status history,
deletion) of every device and virtual machine in the change log, so deleted machines can be
found even if they never held an address. On instances with a very large change log the first run
can take a while; set `backfill_on_migrate` to `False` and run
`python manage.py import_ip_history --native` and `python manage.py import_ip_history --assets`
at a convenient time instead.

Both record only changes not yet recorded (`--native --dry-run` shows how many are pending).
Recorded events are never rewritten: renaming or deleting a device, VM, interface, tenant or VRF
later does not change the names stored with past events.

## Upgrading

1. Read the [changelog](../CHANGELOG.md) for the versions you are skipping, and check the
   [compatibility](compatibility.md) page against your NetBox version.
2. Back up the NetBox database. Migrations only run forward; to roll back you restore the
   backup and reinstall the previous version.
3. Install the new version with the method you used originally:

   ```shell
   source /opt/netbox/venv/bin/activate
   # PyPI
   pip install --upgrade netbox-ip-history          # or: pip install netbox-ip-history==X.Y.Z
   # GitHub: install the new tag and update it in local_requirements.txt
   pip install --upgrade "git+https://github.com/muratbulat/netbox-ip-history.git@vX.Y.Z"
   # Offline: download the new wheel as above, copy it over, update local_requirements.txt
   pip install --no-index --no-deps /opt/netbox/plugins/netbox_ip_history-X.Y.Z-py3-none-any.whl
   ```

4. Migrate and restart, as in step 3:

   ```shell
   cd /opt/netbox/netbox
   python manage.py migrate
   sudo systemctl restart netbox netbox-rq
   ```

### Upgrading from 1.3.1 to 1.3.2

Turkish localization only. There are no migrations and no changes to models, stored records, settings or the
REST API. Install the new package and restart NetBox and its workers; `collectstatic` is not needed.

### Upgrading from 1.3.0 to 1.3.1

- No migrations: install the new package, run `migrate` and restart NetBox and its workers. To roll back,
  reinstall 1.3.0 the same way.
- With `backfill_on_migrate` (default), `migrate` now records asset records for every device and virtual machine
  still in the change log, so deleted machines can be found even if they never held an address. With the setting
  off, run `python manage.py import_ip_history --assets` once (it is idempotent).
- Installations whose events were recorded by 1.1.1 or earlier, or whose address assignments are older than the
  change log, can run `repair_ip_history` again: it now fills owner identity when only the event type differs, and
  adds the previous owner's release of a reassignment (see [REPAIR.md](REPAIR.md)).

### Upgrading from 1.2.0 to 1.3.0

- No migrations and no data changes: install the new package, run `collectstatic` and restart NetBox and its
  workers. To roll back, reinstall 1.2.0 the same way.
- The menu is regrouped (*Investigation*, *History*, *Import*); every URL is unchanged.
- The Events list uses NetBox's quick search; the query language is the same.

### Upgrading from 1.1.1 to 1.2.0

Going from 1.1.1 (or earlier) straight to 1.3.0 follows these notes: migrations 0013–0015 apply the same way.

- Back up the database first. To roll back, restore that backup and reinstall 1.1.1; never migrate the
  plugin to zero on an installation with history (that deletes its tables).
- `migrate` applies migrations 0013 (fingerprint v4), 0014 (VRF identity of native events) and 0015 (asset
  records and the history repair audit tables). They never rewrite recorded event content.
  With `backfill_on_migrate` (default) it also records pending NetBox changes; on a large change log set it
  to `False` and run `python manage.py import_ip_history --native` later.
- After upgrading, run `python manage.py reindex netbox_ip_history` when `enable_global_search` is on.
- 1.2.0 declares `max_version = "4.7.99"`: NetBox 4.8 will refuse to load it until a tested release.
- The events `q` API parameter now uses the free-text syntax (see the [changelog](../CHANGELOG.md)).
- With `backfill_on_migrate` (default), `migrate` records asset records for device/VM changes still in the
  change log (from 1.3.1; with 1.2.0 and 1.3.0 run `python manage.py import_ip_history --assets`).
  Optional: `observe_ip_inventory` records the current inventory as observations.

Upgrading never runs a history repair or an inventory observation by itself. Installations that ran
1.1.1 or earlier can review and repair older records separately: see [REPAIR.md](REPAIR.md).

Check the installed version with `pip show netbox-ip-history`. When upgrading NetBox itself,
`upgrade.sh` reinstalls the plugin from `local_requirements.txt` and runs the migrations.
