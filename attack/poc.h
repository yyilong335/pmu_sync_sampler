#ifndef PMU_POC_H
#define PMU_POC_H

#include <errno.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct poc_options {
	unsigned attempts;
	unsigned max_trials;
};

struct poc_result {
	unsigned requested, attempted, correct, unresolved, value_count;
	unsigned char *values;
};

static unsigned poc_number(const char *text)
{
	char *end;
	unsigned long value;
	errno = 0;
	value = strtoul(text, &end, 10);
	if (errno || !*text || *end || *text == '-' || !value || value > UINT_MAX) {
		fprintf(stderr, "Invalid positive count: %s\n", text);
		exit(2);
	}
	return (unsigned)value;
}

static struct poc_options poc_parse(int argc, char **argv, unsigned defaults)
{
	struct poc_options options = {defaults, 100000};
	for (int i = 1; i < argc; ++i) {
		if (!strcmp(argv[i], "--help")) {
			printf("Usage: %s [--attempts N] [--max-trials N]\n", argv[0]);
			exit(0);
		} else if (!strcmp(argv[i], "--attempts") && i + 1 < argc) {
			options.attempts = poc_number(argv[++i]);
		} else if (!strcmp(argv[i], "--max-trials") && i + 1 < argc) {
			options.max_trials = poc_number(argv[++i]);
		} else {
			fprintf(stderr, "Unknown or incomplete argument: %s\n", argv[i]);
			exit(2);
		}
	}
	return options;
}

static struct poc_result poc_results(unsigned attempts, unsigned values)
{
	struct poc_result result = {attempts, 0, 0, 0, values, NULL};
	result.values = (unsigned char *)malloc(values ? values : 1);
	if (!result.values) {
		perror("result buffer");
		exit(2);
	}
	memset(result.values, 0xff, values);
	return result;
}

/* Formatting and I/O happen after the last attack attempt. */
static int poc_report(const char *family, const char *unit, struct poc_result *r)
{
	printf("{\"family\":\"%s\",\"unit\":\"%s\",\"requested\":%u,"
	       "\"attempted\":%u,\"correct\":%u,\"unresolved\":%u,\"values_hex\":\"",
	       family, unit, r->requested, r->attempted, r->correct, r->unresolved);
	for (unsigned i = 0; i < r->value_count; ++i)
		printf("%02x", r->values[i]);
	puts("\"}");
	free(r->values);
	return 0;
}

#endif
