#include "csi_espidf_adapter.h"

int ravenscope_wrap_espidf_csi(
    uint8_t *output,
    size_t output_capacity,
    const wifi_csi_info_t *csi_info,
    const uint8_t *adr018,
    size_t adr018_length,
    size_t *output_length) {
    if (csi_info == NULL) {
        return -1;
    }
    return ravenscope_wrap_adr018(
        output, output_capacity, csi_info->mac, adr018, adr018_length,
        output_length);
}
