#include <stdio.h>
#include <memory.h>
#include <x86intrin.h>

void maccess(void *p) { asm volatile("movq (%0), %%rax\n" : : "c"(p) : "rax"); }

/* Larger than L1D so the working set cannot stay resident, and every line is
 * explicitly evicted before it is loaded again. MDS samples fill buffers, and
 * a load that hits in L1 never allocates one, so a cache-resident victim
 * produces nothing to leak. */
#define NLINES 32

char __attribute__((aligned(4096))) secret[NLINES * 4096];

int main(int argc, char* argv[]) {
  char key = 'X';
  int i;

  printf("Loading secret value '%c'...\n", key);

  memset(secret, key, sizeof(secret));

  /* load value all the time */
  while(1) {
    for (i = 0; i < NLINES; i++)
      _mm_clflush(secret + i * 4096);
    __sync_synchronize();
    for (i = 0; i < NLINES; i++)
      maccess(secret + i * 4096);
  }
}
