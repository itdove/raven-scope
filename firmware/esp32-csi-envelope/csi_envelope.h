#ifndef RAVENSCOPE_CSI_ENVELOPE_H
#define RAVENSCOPE_CSI_ENVELOPE_H

#include <stddef.h>
#include <stdint.h>

#define RAVENSCOPE_CSI_ENVELOPE_HEADER_SIZE 14u
#define RAVENSCOPE_CSI_ENVELOPE_VERSION 1u

/*
 * Wrap an unchanged ADR-018 datagram with the source MAC from ESP-IDF CSI
 * receive metadata. The MAC is a transmitter address, not an assumed BSSID;
 * RavenScope matches it against its separately configured AP inventory.
 *
 * Returns 0 on success and -1 for invalid arguments, a non-unicast MAC, or
 * insufficient output capacity.
 */
int ravenscope_wrap_adr018(
    uint8_t *output,
    size_t output_capacity,
    const uint8_t source_mac[6],
    const uint8_t *adr018,
    size_t adr018_length,
    size_t *output_length);

#endif
