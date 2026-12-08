# Isolated performance candidate, not a release

Baseline: v1.0.27. The Home Assistant DataUpdateCoordinator serializes normal refreshes and explicit refreshes. The baseline awaits optional TV Guide get_guide in its refresh method, where CurrentProgrammeReader allows an eight-second timeout. This can delay the next confirmed channel read. The candidate removes that dependency, without changing ADB, polling intervals, power handling, channel parsing, APK state or the manifest version.

The regression test runs the actual coordinator methods with a deliberately blocked EPG service. It requires a second TV read to finish before the first EPG response is released, and requires the old title never to be published for the new channel. It also checks coalescing and the number of EPG requests. This is a deterministic concurrency test, not a physical-TV latency benchmark. No production merge or release until the result is reviewed and device evidence is available.
