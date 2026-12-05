# ruff: noqa: E501 -- the legacy CSV export below is kept verbatim, one record per line
"""
Fictional demonstration data for NetBox IP History (screenshots, evaluation, training).

Run it ONLY against a disposable NetBox database that holds nothing else:

    cd <netbox>/netbox
    python manage.py shell -c "import runpy; runpy.run_path('<checkout>/tools/demo/demo_data.py', run_name='__main__')"

Everything is fictional: documentation address ranges (RFC 5737 / RFC 3849), example.com names,
invented users, serials and UUIDs. The story spans 2021-2026:

* 2021-2023: a legacy IPAM, imported once (generic CSV) when NetBox was adopted.
* 2024-2026: changes made in NetBox. They run through NetBox's normal save/delete paths with change
  logging, so the plugin records them exactly as it would in production. A simulated clock
  (``django.utils.timezone.now`` patched per step) dates each change in the past; nothing is written to
  the plugin's tables directly.

Idempotent: a second run detects the demo marker (site slug ``demo-production``) and changes nothing.
For a fresh copy, recreate the database. The plugin setting ``identity_custom_fields`` should map
``vm_uuid`` (see tools/demo/configuration_demo.py) so VM UUIDs become asset identifiers.
"""

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest import mock

from core.models import ObjectType
from dcim.models import Device, DeviceRole, DeviceType, Interface, MACAddress, Manufacturer, Site
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import RequestFactory
from extras.models import CustomField
from ipam.models import VRF, IPAddress
from netbox.context_managers import event_tracking
from tenancy.models import Tenant
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface

from netbox_ip_history.models import ImportSource
from netbox_ip_history.services.import_service import build_importer, run_import

MARKER = "demo-production"
USERS = {}


def when(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@contextmanager
def at(moment, user="alice.ops"):
    """Make NetBox changes at ``moment`` as ``user``, with change logging (as a web request would)."""
    request = RequestFactory().get("/")
    request.id = uuid.uuid4()
    request.user = USERS[user]
    with mock.patch("django.utils.timezone.now", return_value=when(moment)), event_tracking(request):
        yield


def edit(obj, **changes):
    obj = type(obj).objects.get(pk=obj.pk)
    obj.snapshot()
    for key, value in changes.items():
        setattr(obj, key, value)
    obj.save()
    return obj


def vm(name, cluster, site, tenant, vm_uuid, mac, iface="eth0"):
    machine = VirtualMachine.objects.create(
        name=name, cluster=cluster, site=site, tenant=tenant, custom_field_data={"vm_uuid": vm_uuid},
    )
    interface = VMInterface.objects.create(virtual_machine=machine, name=iface)
    give_mac(interface, mac)
    return machine, VMInterface.objects.get(pk=interface.pk)


def server(name, site, tenant, serial, mac, device_type, role, iface="eno1"):
    device = Device.objects.create(
        name=name, site=site, tenant=tenant, serial=serial, device_type=device_type, role=role,
    )
    interface = Interface.objects.create(device=device, name=iface, type="1000base-t")
    give_mac(interface, mac)
    return device, Interface.objects.get(pk=interface.pk)


def give_mac(interface, mac):
    address = MACAddress.objects.create(mac_address=mac, assigned_object=interface)
    interface.snapshot()
    interface.primary_mac_address = address
    interface.save()


def ip(address, interface, vrf, tenant, dns, description=""):
    return IPAddress.objects.create(
        address=address, assigned_object=interface, vrf=vrf, tenant=tenant, dns_name=dns, description=description,
    )


LEGACY_EXPORT = """\
timestamp,ip_address,prefix_length,event_type,vm_name,hostname,mac_address,vrf,tenant,site,cluster,username,description
2021-03-02T09:12:00Z,192.0.2.40,24,assigned,PROD-WEB-01,prod-web-01.example.com,00:50:56:9a:00:40,PROD,E-Commerce,Production DC,PROD-CL01,j.doe,Storefront web
2021-04-12T14:30:00Z,192.0.2.25,24,assigned,LEGACY-ERP-01,legacy-erp-01.example.com,00:50:56:9a:00:25,PROD,Finance,Production DC,PROD-CL01,j.doe,ERP application server
2021-09-01T08:05:00Z,198.51.100.20,25,assigned,DMZ-PROXY-OLD,dmz-proxy.example.com,00:50:56:9a:01:20,DMZ,Platform Engineering,DMZ,DMZ-CL01,m.roe,Reverse proxy
2021-10-18T11:47:00Z,198.51.100.30,25,assigned,DMZ-MAIL-OLD,mail-relay.example.com,00:50:56:9a:01:30,DMZ,Platform Engineering,DMZ,DMZ-CL01,m.roe,Mail relay
2022-11-07T10:02:00Z,192.0.2.25,24,dns_changed,LEGACY-ERP-01,erp.example.com,00:50:56:9a:00:25,PROD,Finance,Production DC,PROD-CL01,j.doe,ERP application server
2023-06-14T13:40:00Z,198.51.100.30,25,unassigned,DMZ-MAIL-OLD,mail-relay.example.com,00:50:56:9a:01:30,DMZ,Platform Engineering,DMZ,DMZ-CL01,m.roe,Mail relay retired
2023-11-28T17:55:00Z,192.0.2.25,24,unassigned,LEGACY-ERP-01,erp.example.com,00:50:56:9a:00:25,PROD,Finance,Production DC,PROD-CL01,j.doe,ERP decommissioned
"""


def seed():
    if Site.objects.filter(slug=MARKER).exists():
        print("Demo data already present: nothing changed.")
        return

    for name in ("alice.ops", "bob.ops", "netops-automation"):
        user, _ = get_user_model().objects.get_or_create(username=name)
        user.set_unusable_password()  # change authors only; nobody logs in as them
        user.is_superuser = name == "alice.ops"  # the administrator who runs the legacy import
        user.save()
        USERS[name] = user

    # 2024-01: NetBox adoption — sites, tenants, VRFs, clusters.
    with at("2024-01-08T09:00:00"):
        sites = {key: Site.objects.create(name=name, slug=slug) for key, name, slug in (
            ("prod", "Production DC", MARKER), ("dmz", "DMZ", "demo-dmz"),
            ("test", "Test Lab", "demo-test-lab"), ("dr", "DR Site", "demo-dr-site"),
        )}
        tenants = {key: Tenant.objects.create(name=name, slug=slug) for key, name, slug in (
            ("shop", "E-Commerce", "e-commerce"), ("fin", "Finance", "finance"),
            ("plat", "Platform Engineering", "platform-engineering"), ("hr", "Human Resources", "human-resources"),
        )}
        vrfs = {key: VRF.objects.create(name=key.upper(), rd=rd, tenant=tenants["plat"]) for key, rd in (
            ("prod", "65000:100"), ("dmz", "65000:200"), ("test", "65000:300"), ("dr", "65000:400"),
        )}
        cluster_type = ClusterType.objects.create(name="Hypervisor cluster", slug="hypervisor-cluster")
        clusters = {name: Cluster.objects.create(name=name, type=cluster_type, scope=sites[site]) for name, site in (
            ("PROD-CL01", "prod"), ("PROD-CL02", "prod"), ("DMZ-CL01", "dmz"), ("TEST-CL01", "test"),
            ("DR-CL01", "dr"),
        )}
        field = CustomField.objects.create(name="vm_uuid", label="VM UUID", type="text")
        field.object_types.set([ObjectType.objects.get_for_model(VirtualMachine)])
        maker = Manufacturer.objects.create(name="Example Systems", slug="example-systems")
        rack_server = DeviceType.objects.create(manufacturer=maker, model="ES-2U Server", slug="es-2u-server")
        role = DeviceRole.objects.create(name="Server", slug="server", color="2196f3")

    # 2024-01-12: the legacy IPAM export is imported once (2021-2023 history).
    with at("2024-01-12T10:30:00"):
        source = ImportSource.objects.create(
            name="Legacy IPAM", slug="legacy-ipam", source_type="generic_csv", source_timezone="UTC",
            description="CSV export of the IPAM used before NetBox",
        )
        data = LEGACY_EXPORT.encode()
        run_import(source, build_importer(source, data), data=data, filename="legacy-ipam-export-2024-01.csv",
                   user=USERS["alice.ops"])

    prod, dmz, test, dr = (vrfs[k] for k in ("prod", "dmz", "test", "dr"))
    shop, fin, plat, hr = (tenants[k] for k in ("shop", "fin", "plat", "hr"))

    # 2024-01 / 2024-02: existing estate entered into NetBox.
    with at("2024-01-15T09:20:00"):
        _, web1 = vm("PROD-WEB-01", clusters["PROD-CL01"], sites["prod"], shop,
                     "4c1a7e52-3f0b-4d8e-9a61-0b5d2c7e4a10", "00:50:56:9a:00:40")
        ip("192.0.2.40/24", web1, prod, shop, "prod-web-01.example.com", "Storefront web")
        ip("2001:db8:100::40/64", web1, prod, shop, "prod-web-01.example.com")
    with at("2024-01-15T09:45:00"):
        db1, db1_nic = server("PROD-DB-01", sites["prod"], fin, "EXS2U-7K2Q9", "3c:ec:ef:00:00:60",
                              rack_server, role)
        ip("192.0.2.60/24", db1_nic, prod, fin, "prod-db-01.example.com", "Primary database")
    with at("2024-01-22T13:05:00", "bob.ops"):
        _, proxy1 = vm("DMZ-PROXY-01", clusters["DMZ-CL01"], sites["dmz"], plat,
                       "9b2f6d41-1c3e-4a7b-8d05-6e2a9f1c3b20", "00:50:56:9a:01:21")
        ip("198.51.100.20/25", proxy1, dmz, plat, "dmz-proxy-01.example.com", "Reverse proxy")
    with at("2024-02-10T10:15:00"):
        app1, app1_nic = vm("PROD-APP-01", clusters["PROD-CL01"], sites["prod"], shop,
                            "1e7d3a90-5b2c-4f61-a8d4-3c9e0f7b2a25", "00:50:56:9a:00:25")
        scenario_a = ip("192.0.2.25/24", app1_nic, prod, shop, "prod-app-01.example.com", "Checkout API")
    with at("2024-02-12T15:30:00"):
        backup, backup_nic = server("PHYSICAL-BACKUP-01", sites["dr"], plat, "EXS2U-3M8D1", "3c:ec:ef:00:04:10",
                                    rack_server, role)
        ip("203.0.113.140/25", backup_nic, dr, plat, "backup-01.example.com", "Backup repository")
    with at("2024-03-05T11:00:00", "bob.ops"):
        test_app, test_nic = vm("TEST-APP-02", clusters["TEST-CL01"], sites["test"], shop,
                                "7a4c2e18-9d3f-4b56-8e10-2f6b8d4c1a42", "00:50:56:9a:02:42")
        test_v4 = ip("203.0.113.42/25", test_nic, test, shop, "test-app-02.example.com", "Payment test")
        ip("2001:db8:300::42/64", test_nic, test, shop, "test-app-02.example.com")
    with at("2024-03-18T09:40:00", "netops-automation"):
        for name, address, mac, uid in (
            ("PROD-WEB-02", "192.0.2.41", "00:50:56:9a:00:41", "5d8e1f73-2a4b-4c9d-b6e0-7f1a3c5e8b41"),
            ("PROD-CACHE-01", "192.0.2.50", "00:50:56:9a:00:50", "2b6c9e04-7f1a-4d3e-9c82-1a5d7b3f6e50"),
        ):
            _, nic = vm(name, clusters["PROD-CL02"], sites["prod"], shop, uid, mac)
            ip(f"{address}/24", nic, prod, shop, f"{name.lower()}.example.com")
    with at("2024-04-09T14:10:00", "bob.ops"):
        _, ci_nic = vm("TEST-CI-01", clusters["TEST-CL01"], sites["test"], plat,
                       "8f3a1c56-4e7b-4d20-a9c3-5b8e2d6f1a11", "00:50:56:9a:02:11")
        ip("203.0.113.11/25", ci_nic, test, plat, "ci-01.example.com", "Build runner")
    with at("2024-05-02T08:30:00"):
        _, dr_app = vm("DR-APP-01", clusters["DR-CL01"], sites["dr"], shop,
                       "3e9b5d27-6c1f-4a8e-b2d4-9a7c1e5f3b25", "00:50:56:9a:04:25")
        ip("192.0.2.25/24", dr_app, dr, shop, "dr-app-01.example.com", "Checkout API (DR copy)")
        _, dr_db = vm("DR-DB-01", clusters["DR-CL01"], sites["dr"], fin,
                      "6a1d8f39-2b5e-4c7a-9e13-4d6b2f8a1c60", "00:50:56:9a:04:60")
        ip("203.0.113.160/25", dr_db, dr, fin, "dr-db-01.example.com", "Database replica")
    with at("2024-06-20T10:00:00", "bob.ops"):
        _, hr_nic = vm("PROD-HR-01", clusters["PROD-CL02"], sites["prod"], hr,
                       "0c5e7a92-8d1b-4f3c-a6e2-1b9d4f7c3e70", "00:50:56:9a:00:70")
        ip("192.0.2.70/24", hr_nic, prod, hr, "hr-portal.example.com", "HR portal")

    # Scenario B: TEST-APP-02 is repurposed (renamed), then deleted.
    with at("2024-09-12T16:25:00", "bob.ops"):
        edit(test_app, name="TEST-PAYMENT-02")
        edit(test_v4, dns_name="test-payment-02.example.com", description="Payment gateway test")

    # Scenario A: 192.0.2.25 moves from PROD-APP-01 to PROD-APP-02, later to PROD-APP-03.
    with at("2025-03-04T07:50:00", "bob.ops"):
        _, app2_nic = vm("PROD-APP-02", clusters["PROD-CL02"], sites["prod"], shop,
                         "a2c4e6f8-1b3d-4e5f-8a7b-9c0d1e2f3a25", "00:50:56:9a:00:26")
        scenario_a = edit(scenario_a, assigned_object=app2_nic, dns_name="prod-app-02.example.com")
    with at("2025-03-10T12:00:00", "bob.ops"):
        edit(app1, name="PROD-APP-01-RETIRED", status="offline")
    with at("2025-06-16T09:00:00", "netops-automation"):
        edit(IPAddress.objects.get(address="192.0.2.70/24"), dns_name="people.example.com")
    with at("2025-08-30T18:40:00", "bob.ops"):
        VirtualMachine.objects.get(pk=test_app.pk).delete()
    with at("2025-11-17T06:30:00", "netops-automation"):
        _, app3_nic = vm("PROD-APP-03", clusters["PROD-CL01"], sites["prod"], shop,
                         "b3d5f7a9-2c4e-4f6a-9b8c-0d1e2f3a4b25", "00:50:56:9a:00:27")
        edit(scenario_a, assigned_object=app3_nic, dns_name="prod-app-03.example.com")

    # Scenario C: the physical database server is replaced and deleted after a hardware refresh.
    with at("2026-02-02T09:15:00"):
        _, db2_nic = vm("PROD-DB-02", clusters["PROD-CL02"], sites["prod"], fin,
                        "c4e6a8b0-3d5f-4a7b-8c9d-1e2f3a4b5c61", "00:50:56:9a:00:61")
        ip("192.0.2.61/24", db2_nic, prod, fin, "prod-db-02.example.com", "Primary database (virtual)")
    with at("2026-02-14T21:10:00"):
        Device.objects.get(pk=db1.pk).delete()
    with at("2026-05-11T10:45:00", "bob.ops"):
        _, proxy2 = vm("DMZ-PROXY-02", clusters["DMZ-CL01"], sites["dmz"], plat,
                       "d5f7b9c1-4e6a-4b8c-9d0e-2f3a4b5c6d22", "00:50:56:9a:01:22")
        ip("198.51.100.22/25", proxy2, dmz, plat, "dmz-proxy-02.example.com", "Reverse proxy")

    # Current inventory as observed today (real clock).
    call_command("observe_ip_inventory")
    print("Demo data created.")


if __name__ == "__main__":
    seed()
