#include "csi_envelope.h"

#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    const uint8_t source_mac[6] = {0x02, 0x11, 0x22, 0x33, 0x44, 0x55};
    const uint8_t adr018[] = {0x01, 0x00, 0x11, 0xc5, 0x07, 0x20};
    uint8_t envelope[64] = {0};
    size_t envelope_length = 0;

    assert(ravenscope_wrap_adr018(
        envelope, sizeof(envelope), source_mac, adr018, sizeof(adr018),
        &envelope_length) == 0);
    assert(envelope_length == RAVENSCOPE_CSI_ENVELOPE_HEADER_SIZE +
                              sizeof(adr018));
    assert(memcmp(envelope, "RSC1", 4) == 0);
    assert(envelope[4] == RAVENSCOPE_CSI_ENVELOPE_VERSION);
    assert(envelope[5] == 1);
    assert(memcmp(envelope + 6, source_mac, sizeof(source_mac)) == 0);
    assert(envelope[12] == sizeof(adr018));
    assert(envelope[13] == 0);
    assert(memcmp(envelope + RAVENSCOPE_CSI_ENVELOPE_HEADER_SIZE,
                  adr018, sizeof(adr018)) == 0);

    const uint8_t multicast_mac[6] = {0x01, 0, 0, 0, 0, 1};
    assert(ravenscope_wrap_adr018(
        envelope, sizeof(envelope), multicast_mac, adr018, sizeof(adr018),
        &envelope_length) == -1);
    assert(ravenscope_wrap_adr018(
        envelope, 10, source_mac, adr018, sizeof(adr018),
        &envelope_length) == -1);

    puts("CSI envelope firmware tests passed");
    return 0;
}
