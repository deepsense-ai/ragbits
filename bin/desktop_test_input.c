/* Private-display input for check_desktop_sway.py --tools.
 * Build in a temporary directory with wayland-client headers and
 * wayland-scanner:
 *
 * curl -fsSL
 * https://raw.githubusercontent.com/swaywm/wlr-protocols/b010a03648b88d143236de193bddbfea0c08bc84/unstable/wlr-virtual-pointer-unstable-v1.xml
 * -o pointer.xml wayland-scanner client-header pointer.xml pointer.h
 * wayland-scanner private-code pointer.xml pointer.c
 * cc -Wall -Wextra -Werror -I. /path/to/bin/desktop_test_input.c pointer.c -o
 * input $(pkg-config --cflags --libs wayland-client)
 *
 * Keep the pointer connected for the entire test; a headless seat has no
 * devices. Only sockets inside the check's private /tmp/ragbits-sway-* directory
 * are accepted. stdin: x y state (0 release, 1 press, 2 move); stdout: ready,
 * then ok per request.
 */
#include "pointer.h"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>
static struct zwlr_virtual_pointer_manager_v1 *manager;
static void global(void *data, struct wl_registry *r, uint32_t id,
                   const char *interface, uint32_t version) {
  (void)data;
  (void)version;
  if (strcmp(interface, zwlr_virtual_pointer_manager_v1_interface.name) == 0)
    manager =
        wl_registry_bind(r, id, &zwlr_virtual_pointer_manager_v1_interface, 1);
}
static void removed(void *data, struct wl_registry *r, uint32_t id) {
  (void)data;
  (void)r;
  (void)id;
}
static const struct wl_registry_listener listener = {global, removed};
int main(int argc, char **argv) {
  if (argc != 2 || strncmp(argv[1], "/tmp/ragbits-sway-", 16) != 0)
    return 2;
  struct wl_display *d = wl_display_connect(argv[1]);
  if (!d)
    return 3;
  struct wl_registry *r = wl_display_get_registry(d);
  wl_registry_add_listener(r, &listener, NULL);
  wl_display_roundtrip(d);
  if (!manager)
    return 4;
  struct zwlr_virtual_pointer_v1 *p =
      zwlr_virtual_pointer_manager_v1_create_virtual_pointer(manager, NULL);
  wl_display_roundtrip(d);
  puts("ready");
  fflush(stdout);
  unsigned x, y, state;
  while (scanf("%u %u %u", &x, &y, &state) == 3) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    uint32_t now = (uint32_t)(t.tv_sec * 1000 + t.tv_nsec / 1000000);
    zwlr_virtual_pointer_v1_motion_absolute(p, now, x, y, 1280, 900);
    zwlr_virtual_pointer_v1_frame(p);
    if (state < 2) {
      zwlr_virtual_pointer_v1_button(p, now, 272, state);
      zwlr_virtual_pointer_v1_frame(p);
    }
    wl_display_roundtrip(d);
    puts("ok");
    fflush(stdout);
  }
  zwlr_virtual_pointer_v1_destroy(p);
  wl_display_roundtrip(d);
  wl_display_disconnect(d);
  return 0;
}
