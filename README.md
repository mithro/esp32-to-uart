# Firmware images, 0.1.4

Built on 26 Dec 2026. As 0.1.3, which runs on a SuperMini, and the board looks for a stronger
access point after a start and while its signal is weak. Tested in an emulator and a
simulation, not on a board yet.

| File | Written at | |
|---|---|---|
| `tasmota32c3-uart.factory.bin` | 0 | the whole flash. **Clears the settings** |
| `tasmota32c3-uart.bin` | 0xe0000 | the firmware alone, or for the *Firmware Upgrade* page. Keeps the settings |
| `tasmota32c3-safeboot.bin` | 0x10000 | the recovery image alone |

These images are GPL-3.0, because they contain Tasmota. Their source is this
repository at commit a6bed8d and the Tasmota release that its
`firmware/build.py` names (v16.1.0).
