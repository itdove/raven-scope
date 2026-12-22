# ESP32 CSI envelope adapter

RavenScope's outer `RSC1` envelope adds a version, flags, the source MAC, and
the payload length to an unchanged ADR-018 datagram. The receiver MAC comes
from the ESP-IDF CSI callback's `wifi_csi_info_t.mac`; it must not be guessed
from the ESP32's configured SSID or network connection.

This repository does not contain a complete ESP-IDF/RuView firmware project.
`csi_espidf_adapter.c` is the ESP-IDF-specific adapter; use it from the
firmware's existing CSI callback after its ADR-018 serializer has produced the
payload:

The envelope layout is fixed: `RSC1` magic (4 bytes), version (1 byte), flags
(1 byte; bit 0 means source MAC present), source MAC (6 bytes), ADR-018 payload
length (unsigned 16-bit little-endian), then the unchanged ADR-018 bytes.
Version 1 currently requires flags to equal `0x01`.

```c
static void publish_csi(const wifi_csi_info_t *info,
                        const uint8_t *adr018, size_t adr018_length,
                        const struct sockaddr *destination,
                        socklen_t destination_length) {
    uint8_t datagram[14 + 1400];
    size_t datagram_length = 0;

    if (ravenscope_wrap_espidf_csi(datagram, sizeof(datagram), info,
                                   adr018, adr018_length,
                                   &datagram_length) != 0) {
        return;
    }

    /* Send datagram[0..datagram_length) to RavenScope using the existing
       trusted-network UDP transport. */
    (void)sendto(udp_socket, datagram, datagram_length, 0,
                 destination, destination_length);
}
```

Keep the existing ADR-018 header/payload bytes intact. RavenScope independently
checks the UDP sender against the receiver's source allowlist and the enclosed
source MAC against its authorized AP BSSID inventory. The envelope is not
cryptographic authentication; use a trusted network.

Run the portable helper tests with:

```sh
make -C firmware/esp32-csi-envelope test
```
