Demo bundle
===========

Copy server/key_registry.csv to the server. Copy the two files under
device/ to the device. Start the device with:

python -m mqtt.device --uid 3038470130373036003B0034 --response-registry demo_bundle/device/response.json --helper-registry demo_bundle/device/helper_data.json

The device directory contains public helper data and one SRAM boot response
only; it must not contain the registered key.
