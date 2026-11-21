#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sched.h>
#include <stdlib.h>
#include <time.h>
#include "../cacheutils.h"
#include "poc.h"

#define THRESHOLD 84
size_t array[256 * 1024];

size_t hit_histogram[600];
size_t miss_histogram[600];
size_t histogram[2][600];

char message[40] = "This is a Flush+Reload attack.\n";

int main(int argc, char **argv)
{
	struct poc_options options = poc_parse(argc, argv, 32);
	struct poc_result result = poc_results(options.attempts, options.attempts);
	/* Iteration budget from --max-trials; capped so a bare run keeps the
	 * collection shape. 32 attempts leak 4 bytes' worth of bits; the total
	 * iteration count matches the old 4x8600 run, so the per-bit budget
	 * is 1/8 and the trace stays ~2000 PMI samples at period 50,000
	 * (collect_pocs.py passes the target explicitly). */
	unsigned iters = options.max_trials > 1075 ? 1075 : options.max_trials;
	srand(time(0));
	memset(array, -1, 256 * 1024 * sizeof(size_t));

	for (unsigned attempt = 0; attempt < options.attempts; attempt++)
	{
		int secret = rand() & 1;
        int seed = rand() % 63 + 1;
		memset(array, -1, 256 * 1024 * sizeof(size_t));
		memset(histogram, 0, sizeof(histogram));
		size_t time, delta;
		for (unsigned i = 0; i < iters; i++)
		{
            flush(array + seed * 1024);
            flush(array);
            for (volatile int z = 0; z < 100; z++) {}
            for (int j = 0; j < 10; j++) {
                maccess(array + seed * secret * 1024);
            }

			time = rdtsc();
			maccess(array + seed * (1 - secret) * 1024);
			delta = rdtsc();
			histogram[1 - secret][MIN(599, delta - time)]++;
			for (volatile int z = 0; z < 100; z++) {}

			time = rdtsc();
			maccess(array + seed * (secret) * 1024);
			delta = rdtsc();
			histogram[secret][MIN(599, delta - time)]++;
			for (volatile int z = 0; z < 100; z++) {}
		}
		int cnt[2] = {0, 0}, modes[2] = {0, 0};
		for (int i = 0; i < 2; i++)
		{
			for (int j = 0; j < 600; j++)
			{
				cnt[i] += histogram[i][j];
				if (cnt[i] > iters / 2)
				{
					modes[i] = j;
					break;
				}
			}
		}
		// printf("%d %d\n", modes[0], modes[1]);
		// for (int i = 0; i < 600; i++) {
		//	printf("%3zu: %10zu %10zu\n", i, histogram[0][i], histogram[1][i]);
		// }
		result.values[result.attempted++] = (modes[0] < modes[1]) ? 0 : 1;
		if ((modes[0] < modes[1] && secret == 0) || (modes[1] < modes[0] && secret == 1))
			result.correct++;
	}
	return poc_report("fr", "bit", &result);
}
