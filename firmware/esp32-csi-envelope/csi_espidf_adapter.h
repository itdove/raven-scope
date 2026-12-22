#ifndef RAVENSCOPE_CSI_ESP_IDF_ADAPTER_H
#define RAVENSCOPE_CSI_ESP_IDF_ADAPTER_H

#include "esp_wifi_types.h"

#include "csi_envelope.h"

/*
 * Wrap an unchanged ADR-018 payload using the source MAC from ESP-IDF CSI
 * receive metadata. The payload must be the existing RuView/ADR-018 datagram.
 */
int ravenscope_wrap_espidf_csi(
    uint8_t *output,
    size_t output_capacity,
    const wifi_csi_info_t *csi_info,
    const uint8_t *adr018,
    size_t adr018_length,
    size_t *output_length);

#endif
