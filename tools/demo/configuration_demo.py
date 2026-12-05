"""
Example NetBox configuration override for the demonstration database (tools/demo/demo_data.py).

Copy it next to NetBox's configuration.py and select it with NETBOX_CONFIGURATION=netbox.configuration_demo.
It reuses the main configuration and only points NetBox at a separate, disposable database.
"""

from .configuration import *  # noqa: F401,F403
from .configuration import DATABASE

DATABASE = {**DATABASE, "NAME": "nbih_demo"}
# Shown in the page footer; keeps the real host name out of screenshots.
HOSTNAME = "netbox-demo"
PLUGINS = ["netbox_ip_history"]
PLUGINS_CONFIG = {
    "netbox_ip_history": {
        "identity_custom_fields": {
            "vm_uuid": {"model": "virtualization.virtualmachine", "custom_field": "vm_uuid", "provider": "Hypervisor"},
        },
    },
}
