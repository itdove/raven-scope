CC ?= cc
CFLAGS ?= -std=c11 -Wall -Wextra -Werror -O2

.PHONY: test
test:
	$(CC) $(CFLAGS) csi_envelope.c test_csi_envelope.c -o /tmp/ravenscope-csi-envelope-test
	/tmp/ravenscope-csi-envelope-test
