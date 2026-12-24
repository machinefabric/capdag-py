"""How long a cartridge's start is given, shared by the host that starts it
and the switch whose identity probe waits on the start.

The host imports the switch, so the bound lives here, where both can."""

# How long a cartridge the host starts has to become ready, in seconds: from
# the spawn until it has greeted the host (HELLO) and answered the identity
# check. A process that ends before then is seen at once, by the end of its
# output, and reported as having ended while starting; this bounds only a
# process that is alive and says nothing. Everything that waits on a start
# (the switch's identity probe among them) waits at least this long, so the
# host's verdict comes first. Mirrors the reference CARTRIDGE_START_TIMEOUT.
CARTRIDGE_START_TIMEOUT = 60.0

# How long a cartridge's answer to the identity probe is waited for once it
# is running, in seconds.
IDENTITY_PROBE_ANSWER_TIMEOUT = 10.0

# How long the identity probe of a master waits for its echo, in seconds. The
# probe is addressed to a cartridge, and a host starts a cartridge that is not
# running to answer it, so the probe waits as long as a host gives a start and
# then for the answer. A start that fails is answered at once, with the
# host's reason. Mirrors the reference IDENTITY_PROBE_TIMEOUT.
IDENTITY_PROBE_TIMEOUT = CARTRIDGE_START_TIMEOUT + IDENTITY_PROBE_ANSWER_TIMEOUT
