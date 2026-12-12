# Channel Sync: design and plan

Telegram is authoritative for new posts and supported edits. A single worker on the VPS reads one allowlisted Telegram channel. SQLite atomically persists the cursor, album members and destination jobs. It saves outcomes independently; the public Dzen bot runs separately, and its delivery is not reported as confirmed by this service.

Approaches: official APIs plus operator packages (selected), hosted third-party relays (not used: require content access and do not establish self-hosted portability), browser automation (not used: no supported RUTUBE contract and fragile). Never fall back from a VK channel to a wall.

Work units: Telegram polling and bounded media retrieval; offline deterministic text conversion; MAX documented publishing and reconciliation; offline VK/RUTUBE package export; SQLite inbox/outbox; CLI, Compose, tests and operator instructions. Tests cover cursor/replay, wrong source, album/order, hidden links and UTF-16, dangerous attachments, ambiguous publish and explicit live opt-in.

On a lost create response, park the job for operator review rather than retry blind. No live credentials in source, no public HTTP listener, no deployment or real publication as part of delivery. Use disposable channels before production. A production claim requires live destination acceptance, not just local tests.
