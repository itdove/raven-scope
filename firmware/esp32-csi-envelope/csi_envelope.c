#include "csi_envelope.h"

#include <string.h>

static int is_unicast_source_mac(const uint8_t mac[6]) {
    uint8_t all_zero = 0;
    for (size_t i = 0; i < 6; ++i) {
        all_zero |= mac[i];
    }
    return all_zero != 0 && (mac[0] & 1u) == 0;
}

int ravenscope_wrap_adr018(
    uint8_t *output,
    size_t output_capacity,
    const uint8_t source_mac[6],
    const uint8_t *adr018,
    size_t adr018_length,
    size_t *output_length) {
    static const uint8_t magic[4] = {'R', 'S', 'C', '1'};
    size_t needed;

    if (output == NULL || source_mac == NULL || adr018 == NULL ||
        output_length == NULL || adr018_length > UINT16_MAX ||
        !is_unicast_source_mac(source_mac)) {
        return -1;
    }
    needed = RAVENSCOPE_CSI_ENVELOPE_HEADER_SIZE + adr018_length;
    if (output_capacity < needed) {
        return -1;
    }

    memcpy(output, magic, sizeof(magic));
    output[4] = RAVENSCOPE_CSI_ENVELOPE_VERSION;
    output[5] = 0x01u; /* source MAC is copied from wifi_csi_info_t.mac */
    memcpy(output + 6, source_mac, 6);
    output[12] = (uint8_t)(adr018_length & 0xffu);
    output[13] = (uint8_t)((adr018_length >> 8) & 0xffu);
    memcpy(output + RAVENSCOPE_CSI_ENVELOPE_HEADER_SIZE,
           adr018, adr018_length);
    *output_length = needed;
    return 0;
}
