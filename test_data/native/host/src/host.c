#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "emela.h"

/* What Emela exports. */
int32_t add(int32_t a, int32_t b);
char *greet(const char *name);
bool is_even(int32_t n);
uint64_t halve(uint64_t n);
em_bytes twice(const uint8_t *data, size_t len);
void *keep(void *h);
void tick(void);

/* The first call starts the runtime, before main does. */
__attribute__((constructor)) static void before_main(void) {
  printf("%d\n", add(2, 3));
  char *s = greet("c");
  printf("%s\n", s);
  free(s);
  em_bytes b = twice((const uint8_t *)"\x01\xff", 2);
  printf("%d %02x%02x%02x%02x\n", (int)b.len, b.data[0], b.data[1], b.data[2], b.data[3]);
  free(b.data);
  int x = 7;
  printf("%d %d %d\n", is_even(3), is_even(4), keep(&x) == &x);
  printf("%llu\n", (unsigned long long)halve(18446744073709551615ull));
  fflush(stdout);
  tick();
}

static void on_text(em_task *task, void *text) { em_complete_string(task, text); }

/* Reads its argument after it has returned. */
void later(const char *text, em_task *task) {
  char *copy = malloc(strlen(text) + 2);
  strcpy(copy, text);
  strcat(copy, "!");
  em_after(5, task, on_text, copy);
}

void at_once(int32_t n, em_task *task) { em_complete_int(task, n + 1); }

void broken(em_task *task) { em_complete_defect(task, "the host gave up"); }
