"""What md (Linux software RAID) calls its jobs, once for every tool."""

# sync_action and last_sync_action while md compares every copy: "check" only
# counts mismatches, "repair" also rewrites them. UniFi's own scrub is a repair
# (the kernel log calls it "requested-resync"). "resync" and "recover" are md
# building or rebuilding an array, which say nothing about mismatches.
MD_SCRUBS = ("check", "repair")
