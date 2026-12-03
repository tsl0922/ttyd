#include <json.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "server.h"

// Satisfy globals referenced by protocol.c without linking server.c
volatile bool force_exit = false;
struct lws_context *context = NULL;
struct server *server = NULL;
struct endpoints endpoints = {"/ws", "/", "/token", ""};

extern json_object *parse_window_size(const char *buf, size_t len, uint16_t *cols, uint16_t *rows, uint16_t *xpixel,
                                      uint16_t *ypixel);

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
  if (size == 0 || size > 65536) return 0;

  uint16_t cols = 80;
  uint16_t rows = 24;
  uint16_t xpixel = 0;
  uint16_t ypixel = 0;
  char cmd = (char)data[0];

  if (cmd == RESIZE_TERMINAL && size > 1) {
    json_object *obj = parse_window_size((const char *)(data + 1), size - 1, &cols, &rows, &xpixel, &ypixel);
    json_object_put(obj);
  } else if (cmd == JSON_DATA) {
    json_object *obj = parse_window_size((const char *)data, size, &cols, &rows, &xpixel, &ypixel);
    if (obj != NULL) {
      struct json_object *o = NULL;
      if (json_object_object_get_ex(obj, "AuthToken", &o)) {
        const char *token = json_object_get_string(o);
        (void)token;
      }
      json_object_put(obj);
    }
  } else {
    // Also exercise raw parse_window_size on arbitrary bytes
    json_object *obj = parse_window_size((const char *)data, size, &cols, &rows, &xpixel, &ypixel);
    json_object_put(obj);
  }
  return 0;
}
