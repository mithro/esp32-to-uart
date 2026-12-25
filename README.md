# Firmware images, 0.1.1

Built on 26 Dec 2026. USB stays on at any time, which 0.1.0 didn't do.

| File | Written at | |
|---|---|---|
| `tasmota32c3-uart.factory.bin` | 0 | the whole flash. **Clears the settings** |
| `tasmota32c3-uart.bin` | 0xe0000 | the firmware alone, or for the *Firmware Upgrade* page. Keeps the settings |
| `tasmota32c3-safeboot.bin` | 0x10000 | the recovery image alone |

These images are GPL-3.0, because they contain Tasmota. Their source is this
repository at commit fca6f6f and the Tasmota release that its
`firmware/build.py` names (v16.1.0).
