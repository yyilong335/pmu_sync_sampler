/* Shared control: argument/result setup and one final report, no attack.
 * Its sampler trace estimates common startup and reporting cost. Head and
 * tail are split evenly offline because this program has no phase marker. */
#include "poc.h"

int main(int argc, char **argv)
{
	struct poc_options options = poc_parse(argc, argv, 4);
	struct poc_result result = poc_results(options.attempts, options.attempts);

	memset(result.values, 'X', result.value_count);
	result.attempted = result.correct = options.attempts;
	return poc_report("calibration", "byte", &result);
}
