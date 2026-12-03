#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "server.h"

volatile bool force_exit = false;
struct lws_context *context = NULL;
struct server *server = NULL;
struct endpoints endpoints = {"/ws", "/", "/token", ""};

extern bool check_origin_against_host(const char *origin, const char *host);

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
  if (size == 0 || size > 4096) return 0;

  // Split input on first newline (or midpoint) into NUL-terminated origin & host
  const uint8_t *sep = memchr(data, '\n', size);
  size_t origin_len = sep ? (size_t)(sep - data) : size / 2;
  size_t host_off = sep ? origin_len + 1 : origin_len;
  size_t host_len = size - host_off;

  char *origin = malloc(origin_len + 1);
  char *host = malloc(host_len + 1);
  if (!origin || !host) {
    free(origin);
    free(host);
    return 0;
  }

  memcpy(origin, data, origin_len);
  origin[origin_len] = '\0';
  memcpy(host, data + host_off, host_len);
  host[host_len] = '\0';

  (void)check_origin_against_host(origin, host);

  free(origin);
  free(host);
  return 0;
}
