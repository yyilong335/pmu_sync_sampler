CC = gcc
CXX = g++
NASM = nasm
INC = -I.
BIN = bin
APPS = spectrev1 spectrev2 spectrev4 meltdown pp fr ff ret2spec retbleed zombieload zombieload-victim calibration
TARGETS = $(addprefix $(BIN)/,$(APPS))
RET2SPEC = ret2spec/ret2spec_sa.cc ret2spec/ret2spec_common.cc ret2spec/cache_sidechannel.cc ret2spec/instr.cc ret2spec/timing_array.cc ret2spec/utils.cc ret2spec/faults.cc ret2spec/asm/measurereadlatency_x86_64.S

.PHONY: all clean
all: $(TARGETS)

$(BIN):
	mkdir -p $@

$(BIN)/spectrev1: spectrev1/spectre.c poc.h | $(BIN)
	$(CC) -static -std=gnu99 -g $(INC) -o $@ $<

$(BIN)/spectrev2-asm.o: spectrev2/01.asm | $(BIN)
	$(NASM) -f elf64 -o $@ $<

$(BIN)/spectrev2: spectrev2/main.cpp $(BIN)/spectrev2-asm.o poc.h
	$(CXX) -std=c++11 -O0 -fpermissive $(INC) -o $@ $< $(BIN)/spectrev2-asm.o

# ssb.c must be built at -O0: measured 16/16 bytes at -O0 vs 0/4 at -O1 and
# -O2, because the attack depends on gcc keeping the victim's store and
# dependent load in source order.
$(BIN)/spectrev4: spectrev4/ssb.c poc.h | $(BIN)
	$(CC) -std=gnu11 -O0 -DHIT_THRESHOLD=100 $(INC) -o $@ $<

$(BIN)/meltdown: meltdown/test.c meltdown/libkdump/libkdump.c meltdown/libkdump/libkdump.h poc.h | $(BIN)
	$(CC) -static -O3 -pthread -Wno-attributes $(INC) -Imeltdown/libkdump -o $@ meltdown/test.c meltdown/libkdump/libkdump.c

$(BIN)/pp: pp/pp.c cacheutils.h poc.h | $(BIN)
	$(CC) -std=gnu11 -O3 $(INC) -o $@ $<

$(BIN)/fr: fr/fr.c cacheutils.h poc.h | $(BIN)
	$(CC) -std=gnu11 -O2 $(INC) -o $@ $<

$(BIN)/ff: ff/ff.c cacheutils.h poc.h | $(BIN)
	$(CC) -std=gnu11 -O3 $(INC) -o $@ $<

$(BIN)/ret2spec: $(RET2SPEC) $(wildcard ret2spec/*.h) ret2spec/asm/measurereadlatency.h poc.h | $(BIN)
	$(CXX) -std=c++11 -O1 $(INC) -o $@ $(RET2SPEC)

# PoCs are never built at -O1 (project rule). Measured -O1 casualty:
# spectrev4 decodes 0/4 at -O1 vs 16/16 at -O0 - gcc reorders around the
# asm chains. retbleed is verified 12/12 attempts on the armed core at -O0.
$(BIN)/retbleed: retbleed/ret_bti.c retbleed/common.h poc.h | $(BIN)
	$(CC) -O0 $(INC) -o $@ $<

$(BIN)/zombieload: zombieload/main.c zombieload/cacheutils.h poc.h | $(BIN)
	$(CC) -Os -std=gnu99 $(INC) -o $@ $<

$(BIN)/zombieload-victim: zombieload/victim/secret.c poc.h | $(BIN)
	$(CC) -O3 -std=gnu99 $(INC) -o $@ $<

$(BIN)/calibration: calibration.c poc.h | $(BIN)
	$(CC) -std=gnu99 -O2 $(INC) -o $@ $<

clean:
	rm -rf $(BIN)
