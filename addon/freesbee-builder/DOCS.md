# Freesbee Device Builder

Write a Zigbee device as YAML, build the firmware, download the OTA file (`.zigbee`) or the full flash image.

Open **Freesbee Builder** in the sidebar. The device files are the `*.yaml` of the add-on's configuration
folder (`/addon_configs/<id>_freesbee_builder` on the host, reachable with the Samba or SSH add-ons).
The builds are kept in the add-on's data and survive restarts; the first build of a chip is the slowest.

Buttons of a device: **Edit** (the YAML, with Validate), **Install** (build, then the files to download),
**Logs**, and in the menu **Validate**, **Generate project** and **Delete**.

Flashing: download the full image (`*-full.bin`) and flash it with the tool of the chip, or serve the `.zigbee`
file to Zigbee2MQTT/ZHA as an OTA update. Only one build runs at a time.
