#include <stdint.h>
#include <stddef.h>
#include <stdarg.h>
#include <inttypes.h>

#define LOBYTE(x) ((uint8_t)((x) & 0xFF))
#define HIBYTE(x) ((uint8_t)(((x) >> 8) & 0xFF))
#define LOWORD(x) ((uint16_t)((x) & 0xFFFF))
#define HIWORD(x) ((uint16_t)(((x) >> 16) & 0xFFFF))
#define LODWORD(x) ((uint32_t)(x))
#define HIDWORD(x) ((uint32_t)(((uint64_t)(x) >> 32)))

extern uint32_t dword_12B250;
extern uint32_t off_12B254;
extern uint32_t dword_12B24C;

// get_bt_device_state @ 0x12b170, size 218 bytes
// Build and submit what appears to be a type-64 RF request for one VIF.
int  get_bt_device_state(int vif_index, int completion_callback, int completion_arg)
{
  int vif_table_base; // r9
  int vif_entry; // r3
  int rf_entry_index; // r5
  int channel_context; // r3
  int acquire_mode; // r0
  int acquire_result; // r0
  int request_context; // r4
  uint16_t *sequence_base; // lr
  int rf_config_entry; // r1
  uint64_t request_ptr_pair; // kr00_8
  int16_t request_sequence; // r5
  int vif_entry_temp; // r9
  int payload_word; // r0
  int rf_config_word; // r9

  // The table stride appears to be 1320 bytes per VIF; byte +116 selects
  // the 696-byte RF configuration entry.
  vif_table_base = dword_12B250;
  vif_entry = dword_12B250 + 1320 * vif_index;
  rf_entry_index = *(uint8_t *)(vif_entry + 116);

  if ( *(uint8_t *)(vif_entry + 1224) )
  {
    acquire_result = lock_acquire(1, 26);
    request_context = acquire_result;
    if ( acquire_result )
    {
build_request:
      sequence_base = off_12B254;
      rf_config_entry = dword_12B24C + 696 * rf_entry_index;
      request_ptr_pair = *(uint64_t *)(acquire_result + 72);
      request_sequence = *((uint16_t *)off_12B254 + 254);

      // The 64-bit load is used as a pair of pointer-sized halves: the low half
      // is request payload storage; the high half appears to be a control/descriptor object.
      *(uint32_t *)(request_ptr_pair + 112) = *(uint32_t *)(rf_config_entry + 38);
      vif_entry_temp = vif_table_base + 1320 * vif_index;
      *(uint8_t *)(request_ptr_pair + 108) = 64;
      *(uint16_t *)(request_ptr_pair + 116) = *(uint16_t *)(rf_config_entry + 42);

      // VIF-entry bytes 100..105 appear to be a six-byte MAC address,
      // copied here as a 32-bit word plus a 16-bit tail.
      payload_word = *(uint32_t *)(vif_entry_temp + 100);
      LOWORD(vif_entry_temp) = *(uint16_t *)(vif_entry_temp + 104);
      *(uint32_t *)(request_ptr_pair + 118) = payload_word;
      LOWORD(payload_word) = *(uint16_t *)(rf_config_entry + 42);
      *(uint16_t *)(request_ptr_pair + 122) = vif_entry_temp;

      // Index 254 in this halfword array appears to be a sequence counter.
      ++request_sequence;
      rf_config_word = *(uint32_t *)(rf_config_entry + 38);
      *(uint16_t *)(request_ptr_pair + 128) = payload_word;
      *(uint8_t *)(request_ptr_pair + 109) = 0;
      *(uint8_t *)(request_ptr_pair + 110) = 0;
      *(uint8_t *)(request_ptr_pair + 111) = 0;
      *(uint32_t *)(request_ptr_pair + 124) = rf_config_word;
      sequence_base[254] = request_sequence;
      *(uint8_t *)(request_ptr_pair + 132) = 0;
      *(uint8_t *)(request_ptr_pair + 133) = 0;
      *(uint16_t *)(request_ptr_pair + 130) = 16 * request_sequence;
      *(uint32_t *)(HIDWORD(request_ptr_pair) + 24) = 0;

      *(uint8_t *)(request_context + 28) = vif_index;
      *(uint8_t *)(request_context + 29) = *(uint8_t *)(rf_config_entry + 35);
      // Context +88/+92 are the completion callback and its argument.
      *(uint32_t *)(request_context + 88) = completion_callback;
      *(uint32_t *)(request_context + 92) = completion_arg;
      return sec_check(request_context, 5);
    }
  }
  else
  {
    channel_context = *(uint32_t *)(vif_entry + 72);
    acquire_mode = *(uint8_t *)(channel_context + 4);
    if ( *(uint8_t *)(channel_context + 4) )
      acquire_mode = 1;
    acquire_result = lock_acquire(acquire_mode, 26);
    request_context = acquire_result;
    if ( acquire_result )
      goto build_request;
  }
  return acquire_result;
}

