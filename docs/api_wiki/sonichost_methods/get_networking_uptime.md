# get_networking_uptime

- [Overview](#overview)
- [Examples](#examples)
- [Arguments](#arguments)
- [Expected Output](#expected-output)

## Overview
Returns time since `networking` service started on the host.

## Examples
```
def test_fun(duthosts, rand_one_dut_hostname):
    duthost = duthosts[rand_one_dut_hostname]

    time_since_networking = duthost.get_networking_uptime()
```

## Arguments
Takes no arguments.

## Expected Output
<<<<<<< HEAD
Returns a nonnegative `datetime.timedelta` representing the time since the `networking` service started, measured using the DUT's monotonic clock.

If the duration cannot be calculated, the method logs an error and returns `None`. This includes missing or invalid timestamp data and failures to read the DUT's current monotonic clock.

Errors querying the `networking` service properties propagate to the caller.
=======
Returns a nonnegative `datetime.timedelta` representing the time since the network stack last (re)started, measured using the DUT's monotonic clock. That is the `networking` service's start time, or the `swss` service's start time on a container DUT (docker-disco), where `networking` is masked.

Never returns `None`. If no start timestamp is available, or the DUT's monotonic clock cannot be read, the method logs a warning and returns `timedelta(0)` ("just restarted"), so callers that subtract it from a stabilization budget wait longer, not shorter.
>>>>>>> 275098d7c ([sync][master] Sync sonic-mgmt with upstream sonic-mgmt (#5943))
